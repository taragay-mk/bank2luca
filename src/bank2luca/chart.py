"""Hesap planı (Luca hesap planı / mizan) yükleme, önbellekleme ve doğrulama."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from bank2luca.models import AccountInfo
from bank2luca.tabular import (
    find_header_row,
    fold_turkish,
    map_header_indices,
    read_tabular_rows,
)

ACCOUNT_CODE_RE = re.compile(r"^\d{3}(?:[.\-]\d+)*$")

CHART_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "code": ("hesap kodu", "kod", "account code", "hesap no", "kebir"),
    "name": ("hesap adi", "hesap ismi", "adi", "aciklama", "account name", "ad"),
    "currency": ("para birimi", "doviz", "pb", "currency"),
}


class ChartOfAccounts:
    """Hesap kodları dizini ve arama/doğrulama yardımcısı."""

    def __init__(self, accounts: Iterable[AccountInfo] = ()) -> None:
        self._accounts: dict[str, AccountInfo] = {}
        for acc in accounts:
            if acc.code:
                self._accounts[acc.code.strip()] = acc

    def __len__(self) -> int:
        return len(self._accounts)

    def __contains__(self, code: object) -> bool:
        return isinstance(code, str) and code.strip() in self._accounts

    def get(self, code: str) -> AccountInfo | None:
        """Hesap koduna göre bilgi döndürür."""
        return self._accounts.get(code.strip())

    def all_accounts(self) -> list[AccountInfo]:
        """Tüm hesapları kod sırasıyla döndürür."""
        return [self._accounts[k] for k in sorted(self._accounts)]

    def is_valid_code(self, code: str) -> bool:
        """Kodun dolu olup olmadığını ve varsa hesap planında bulunduğunu kontrol eder."""
        clean = code.strip()
        if not clean:
            return False
        if not self._accounts:
            return bool(ACCOUNT_CODE_RE.match(clean))
        return clean in self._accounts

    def name_of(self, code: str) -> str:
        """Hesap kodunun adını döndürür; yoksa boş dize."""
        info = self.get(code)
        return info.name if info else ""

    def search(self, query: str, limit: int = 10) -> list[AccountInfo]:
        """Kod veya ad üzerinden en uygun hesap adaylarını bulur."""
        folded_query = fold_turkish(query)
        if not folded_query:
            return self.all_accounts()[:limit]
        tokens = [tok for tok in folded_query.split() if len(tok) > 1]
        scored: list[tuple[int, AccountInfo]] = []
        for acc in self._accounts.values():
            haystack = fold_turkish(f"{acc.code} {acc.name}")
            if folded_query in haystack:
                scored.append((100, acc))
                continue
            hits = sum(1 for tok in tokens if tok in haystack)
            if hits > 0:
                scored.append((hits * 10, acc))
        scored.sort(key=lambda pair: (-pair[0], pair[1].code))
        return [acc for _, acc in scored[:limit]]

    def save_cache(self, path: Path) -> Path:
        """Hesap planını `accounts_cache.json` biçiminde kaydeder."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "count": len(self._accounts),
            "accounts": [acc.to_dict() for acc in self.all_accounts()],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    @classmethod
    def load_cache(cls, path: Path) -> ChartOfAccounts:
        """`accounts_cache.json` dosyasından hesap planı yükler."""
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("accounts", []) if isinstance(data, dict) else []
        accounts = [AccountInfo.from_dict(item) for item in items if isinstance(item, dict)]
        return cls(accounts)

    @classmethod
    def from_file(cls, path: Path) -> ChartOfAccounts:
        """XLSX veya CSV hesap planı dosyasından `ChartOfAccounts` oluşturur."""
        rows = read_tabular_rows(path)
        header_info = find_header_row(
            rows,
            [CHART_COLUMN_ALIASES["code"], CHART_COLUMN_ALIASES["name"]],
            min_matches=2,
        )
        if header_info is None:
            return cls(_parse_headerless_rows(rows))
        header_idx, headers = header_info
        mapping = map_header_indices(headers, CHART_COLUMN_ALIASES)
        if "code" not in mapping:
            return cls()
        return cls(_extract_accounts(rows[header_idx + 1 :], mapping))


def _extract_accounts(
    data_rows: list[list[Any]],
    mapping: dict[str, int],
) -> list[AccountInfo]:
    code_idx = mapping["code"]
    name_idx = mapping.get("name")
    curr_idx = mapping.get("currency")
    accounts: list[AccountInfo] = []
    for row in data_rows:
        if code_idx >= len(row) or row[code_idx] is None:
            continue
        code = str(row[code_idx]).strip()
        if not ACCOUNT_CODE_RE.match(code):
            continue
        name = (
            str(row[name_idx]).strip()
            if name_idx is not None and name_idx < len(row) and row[name_idx] is not None
            else ""
        )
        currency = (
            str(row[curr_idx]).strip().upper()
            if curr_idx is not None and curr_idx < len(row) and row[curr_idx] is not None
            else "TRY"
        )
        accounts.append(AccountInfo(code=code, name=name, currency=currency or "TRY"))
    return accounts


def _parse_headerless_rows(rows: list[list[Any]]) -> list[AccountInfo]:
    accounts: list[AccountInfo] = []
    for row in rows:
        if len(row) < 2 or row[0] is None:
            continue
        code = str(row[0]).strip()
        if not ACCOUNT_CODE_RE.match(code):
            continue
        name = str(row[1]).strip() if row[1] is not None else ""
        accounts.append(AccountInfo(code=code, name=name))
    return accounts
