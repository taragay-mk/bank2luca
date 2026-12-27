"""bank2luca veri modelleri."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

Direction = Literal["in", "out"]
RuleDirection = Literal["in", "out", "any"]
ProfileMode = Literal["split_columns", "signed_amount"]
DecisionSource = Literal["rule", "memory", "llm", "unmatched"]


@dataclass(frozen=True)
class ProfileConfig:
    """Banka ekstresi sütun ve biçim eşleştirme profili."""

    name: str
    description: str = ""
    mode: ProfileMode = "split_columns"
    encoding: str = "utf-8-sig"
    delimiter: str = ";"
    skip_rows: int = 0
    date_formats: tuple[str, ...] = ("%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y")
    default_currency: str = "TRY"
    bank_account_code: str = ""
    debit_is_inflow: bool = True
    positive_is_inflow: bool = True
    columns: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class StatementRow:
    """Banka ekstresinden okunmuş tek bir normalize hareket satırı."""

    row_index: int
    txn_date: date
    description: str
    amount: Decimal
    direction: Direction
    reference: str = ""
    currency: str = "TRY"
    balance: Decimal | None = None
    counterparty: str = ""
    sanitized_description: str = ""
    exchange_rate: Decimal | None = None
    source_file: str = ""

    @property
    def abs_amount(self) -> Decimal:
        """Tutarın mutlak değerini döndürür."""
        return abs(self.amount)


@dataclass(frozen=True)
class AccountInfo:
    """Hesap planındaki (mizan/Luca hesap planı) tek bir hesap."""

    code: str
    name: str
    currency: str = "TRY"

    def to_dict(self) -> dict[str, str]:
        """JSON önbellek için sözlük gösterimi."""
        return {"code": self.code, "name": self.name, "currency": self.currency}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccountInfo:
        """Sözlükten AccountInfo oluşturur."""
        return cls(
            code=str(data["code"]).strip(),
            name=str(data.get("name", "")).strip(),
            currency=str(data.get("currency", "TRY")).strip() or "TRY",
        )


@dataclass(frozen=True)
class Rule:
    """Otomatik muhasebeleştirme kuralı."""

    rule_id: str
    name: str
    priority: int
    account_code: str
    direction: RuleDirection = "any"
    keywords: tuple[str, ...] = ()
    regex: str = ""
    description_template: str = ""
    confidence: float = 0.85
    review_required: bool = False
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None


@dataclass(frozen=True)
class MatchDecision:
    """Bir banka hareketi için seçilen karşı hesap kararı."""

    account_code: str
    source: DecisionSource
    confidence: float
    reason: str
    review_required: bool = False
    rule_id: str = ""
    account_name: str = ""


@dataclass(frozen=True)
class VoucherLine:
    """Luca MMP 14 sütunlu mahsup fişi (MF) satırı."""

    voucher_no: str
    voucher_date: date
    voucher_description: str
    account_code: str
    document_no: str
    document_date: date
    line_description: str
    debit: Decimal = Decimal("0.00")
    credit: Decimal = Decimal("0.00")
    quantity: Decimal | None = None
    document_type: str = "MF"
    currency: str = "TRY"
    exchange_rate: Decimal | None = None
    fx_amount: Decimal | None = None


@dataclass(frozen=True)
class JournalEntry:
    """Öğrenme amacıyla e-Defter XML veya Luca Yevmiye XLSX'ten okunan kayıt."""

    entry_no: str
    entry_date: date
    description: str
    account_code: str
    account_name: str
    debit: Decimal
    credit: Decimal
    counterpart_codes: tuple[str, ...] = ()
    source: str = ""


@dataclass(frozen=True)
class IngestedFileRecord:
    """İşlenmiş veya öğrenilmiş bir dosyanın hafıza kaydı."""

    sha256: str
    filename: str
    kind: str
    ingested_at: str
    row_count: int = 0
    notes: str = ""


@dataclass(frozen=True)
class PipelineResult:
    """Tek bir ekstre çalıştırmasının özet sonucu."""

    statement_path: Path
    profile_name: str
    bank_account_code: str
    luca_output_path: Path
    review_report_path: Path
    row_count: int
    voucher_count: int
    voucher_line_count: int
    matched_count: int
    unmatched_count: int
    review_count: int
    total_in: Decimal
    total_out: Decimal
    llm_used: int = 0
    skipped_already_ingested: bool = False
    warnings: tuple[str, ...] = ()
