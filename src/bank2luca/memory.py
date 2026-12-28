"""Öğrenilmiş hesap eşleştirme hafızası ve `ingested_files` takibi."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bank2luca.models import IngestedFileRecord, MatchDecision
from bank2luca.sanitizer import normalize_matching_key
from bank2luca.workspace import atomic_write_text

MEMORY_SCHEMA_VERSION = 1


def compute_file_sha256(path: Path) -> str:
    """Dosyanın SHA-256 özetini akış halinde hesaplar."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class MemoryStore:
    """JSON tabanlı müşteri hafızası (karşı hesap öğrenme + işlenmiş dosya kaydı)."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        sha_cache: dict[Path, str] | None = None,
    ) -> None:
        self.path = path
        self.mappings: dict[str, dict[str, Any]] = {}
        self.ingested_files: dict[str, dict[str, Any]] = {}
        self.bank_map: dict[str, str] = {}
        self.metadata: dict[str, Any] = {"version": MEMORY_SCHEMA_VERSION}
        self._token_cache: dict[str, frozenset[str]] = {}
        self._sha_cache: dict[Path, str] = sha_cache if sha_cache is not None else {}

    def _index_mapping_key(self, key: str) -> None:
        self._token_cache[key] = frozenset(key.split())

    def _sha256(self, path: Path) -> str:
        resolved = path.resolve()
        cached = self._sha_cache.get(resolved)
        if cached is not None:
            return cached
        digest = compute_file_sha256(path)
        self._sha_cache[resolved] = digest
        return digest

    @classmethod
    def load(
        cls,
        path: Path,
        *,
        sha_cache: dict[Path, str] | None = None,
    ) -> MemoryStore:
        """Diskten hafıza dosyasını yükler; yoksa boş store döndürür."""
        store = cls(path=path, sha_cache=sha_cache)
        if not path.is_file():
            return store
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            store.mappings = dict(raw.get("mappings", {}))
            for key in store.mappings:
                store._index_mapping_key(key)
            store.ingested_files = dict(raw.get("ingested_files", {}))
            store.bank_map = {
                str(k): str(v).strip() for k, v in raw.get("bank_map", {}).items() if str(v).strip()
            }
            store.metadata = dict(raw.get("metadata", {"version": MEMORY_SCHEMA_VERSION}))
        return store

    def save(self, target_path: Path | None = None) -> Path:
        """Hafızayı atomik biçimde JSON dosyasına yazar."""
        out_path = target_path or self.path
        if out_path is None:
            raise ValueError("Hafıza kayıt yolu tanımlı değil.")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_dict()
        atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False, indent=2))
        self.path = out_path
        return out_path

    def to_dict(self) -> dict[str, Any]:
        """Dışa aktarma için tüm hafıza içeriğini sözlük olarak döndürür."""
        return {
            "metadata": {
                **self.metadata,
                "version": MEMORY_SCHEMA_VERSION,
                "updated_at": datetime.now(UTC).isoformat(),
            },
            "mappings": self.mappings,
            "ingested_files": self.ingested_files,
            "bank_map": self.bank_map,
        }

    def lookup_bank_account(self, key: str) -> str | None:
        """Kalıcı `hesap_no/iban -> 102.*` eşleşmesini döndürür."""
        clean_key = key.strip()
        if not clean_key:
            return None
        return self.bank_map.get(clean_key) or None

    def learn_bank_account(self, key: str, account_code: str) -> None:
        """`hesap_no/iban -> 102.*` eşleşmesini kalıcı hafızaya kaydeder."""
        clean_key = key.strip()
        clean_code = account_code.strip()
        if clean_key and clean_code:
            self.bank_map[clean_key] = clean_code

    def learn(
        self,
        text: str,
        account_code: str,
        direction: str = "any",
        source: str = "journal",
        weight: int = 1,
        *,
        own_company_name: str = "",
    ) -> str | None:
        """Bir açıklama anahtarını karşı hesap koduyla hafızaya işler."""
        clean_code = account_code.strip()
        key = normalize_matching_key(text, own_company_name=own_company_name)
        if not clean_code or not key:
            return None
        entry = self.mappings.setdefault(
            key,
            {
                "account_code": clean_code,
                "counts": {},
                "directions": {},
                "source": source,
            },
        )
        counts: dict[str, int] = entry.setdefault("counts", {})
        counts[clean_code] = counts.get(clean_code, 0) + max(weight, 1)
        directions: dict[str, int] = entry.setdefault("directions", {})
        directions[direction] = directions.get(direction, 0) + max(weight, 1)
        best_code = max(counts, key=lambda code: counts[code])
        entry["account_code"] = best_code
        entry["source"] = source
        entry["updated_at"] = datetime.now(UTC).isoformat()
        self._index_mapping_key(key)
        return key

    def lookup(
        self,
        text: str,
        direction: str = "any",
        *,
        excluded_codes: set[str] | None = None,
        own_company_name: str = "",
    ) -> MatchDecision | None:
        """Açıklamaya göre hafızada en güçlü (açık) hesap eşleşmesini döndürür."""
        key = normalize_matching_key(text, own_company_name=own_company_name)
        if not key:
            return None
        entry = self.mappings.get(key)
        if entry is None:
            entry = self._fuzzy_lookup(key)
        if entry is None:
            return None

        counts: dict[str, int] = entry.get("counts", {})
        account_code = str(entry.get("account_code", "")).strip()
        if excluded_codes and account_code in excluded_codes:
            account_code = next(
                (
                    code.strip()
                    for code, _cnt in sorted(
                        counts.items(),
                        key=lambda kv: (-kv[1], kv[0]),
                    )
                    if code.strip() and code.strip() not in excluded_codes
                ),
                "",
            )
        if not account_code:
            return None
        total = sum(counts.values()) or 1
        top = counts.get(account_code, 1)
        consistency = top / total
        confidence = round(min(0.96, 0.65 + 0.30 * consistency), 2)
        directions = entry.get("directions", {})
        if (
            direction != "any"
            and directions
            and direction not in directions
            and "any" not in directions
        ):
            confidence = round(max(0.55, confidence - 0.15), 2)
        return MatchDecision(
            account_code=account_code,
            source="memory",
            confidence=confidence,
            reason=f"Hafıza eşleşmesi ({top}/{total} kayıt)",
            review_required=confidence < 0.78,
        )

    def _fuzzy_lookup(self, key: str) -> dict[str, Any] | None:
        key_tokens = frozenset(key.split())
        if len(key_tokens) < 2:
            return None
        best_score = 0.0
        best_entry: dict[str, Any] | None = None
        for stored_key, entry in self.mappings.items():
            stored_tokens = self._token_cache.get(stored_key)
            if stored_tokens is None:
                stored_tokens = frozenset(stored_key.split())
                self._token_cache[stored_key] = stored_tokens
            if not stored_tokens:
                continue
            overlap = len(key_tokens & stored_tokens)
            score = overlap / max(len(key_tokens), len(stored_tokens))
            if score >= 0.75 and score > best_score:
                best_score = score
                best_entry = entry
        return best_entry

    def forget(self, pattern: str, *, dry_run: bool = False) -> dict[str, int]:
        """`pattern` içeren `mappings` ve `bank_map` kayıtlarını hafızadan siler."""
        needle = pattern.strip().casefold()
        if not needle:
            raise ValueError("Silme deseni boş olamaz.")
        matched_mappings = [k for k in self.mappings if needle in k.casefold()]
        matched_bank_keys = [
            k for k, v in self.bank_map.items() if needle in k.casefold() or needle in v.casefold()
        ]
        if not dry_run:
            for key in matched_mappings:
                self.mappings.pop(key, None)
                self._token_cache.pop(key, None)
            for key in matched_bank_keys:
                self.bank_map.pop(key, None)
        return {
            "mappings": len(matched_mappings),
            "bank_map": len(matched_bank_keys),
        }

    def is_file_ingested(self, path: Path, kind: str | None = None) -> bool:
        """Dosyanın SHA-256 özetinin daha önce işlenip işlenmediğini kontrol eder."""
        sha = self._sha256(path)
        record = self.ingested_files.get(sha)
        if not record:
            return False
        return kind is None or record.get("kind") == kind

    def mark_file_ingested(
        self,
        path: Path,
        kind: str,
        row_count: int = 0,
        notes: str = "",
    ) -> IngestedFileRecord:
        """Dosyayı SHA-256 özetiyle `ingested_files` tablosuna kaydeder."""
        sha = self._sha256(path)
        record = IngestedFileRecord(
            sha256=sha,
            filename=path.name,
            kind=kind,
            ingested_at=datetime.now(UTC).isoformat(),
            row_count=row_count,
            notes=notes,
        )
        self.ingested_files[sha] = {
            "sha256": record.sha256,
            "filename": record.filename,
            "kind": record.kind,
            "ingested_at": record.ingested_at,
            "row_count": record.row_count,
            "notes": record.notes,
        }
        return record

    def list_ingested_files(self) -> list[IngestedFileRecord]:
        """Kayıtlı `ingested_files` listesini zaman sırasıyla döndürür."""
        items = [
            IngestedFileRecord(
                sha256=str(rec.get("sha256", sha)),
                filename=str(rec.get("filename", "")),
                kind=str(rec.get("kind", "")),
                ingested_at=str(rec.get("ingested_at", "")),
                row_count=int(rec.get("row_count", 0)),
                notes=str(rec.get("notes", "")),
            )
            for sha, rec in self.ingested_files.items()
        ]
        return sorted(items, key=lambda r: r.ingested_at)

    def export_to(self, output_path: Path) -> Path:
        """Hafızayı dışa aktarılabilir bir JSON dosyasına atomik olarak yazar."""
        atomic_write_text(
            output_path,
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
        )
        return output_path

    @staticmethod
    def _merge_positive_counts(target: dict[str, int], incoming: Any) -> None:
        if not isinstance(incoming, dict):
            return
        for key, cnt in incoming.items():
            if isinstance(cnt, bool):
                continue
            try:
                cnt_int = int(cnt)
            except (TypeError, ValueError):
                continue
            if cnt_int > 0:
                key_str = str(key)
                target[key_str] = target.get(key_str, 0) + cnt_int

    def _merge_bank_map(self, incoming_bank_map: Any) -> int:
        if not isinstance(incoming_bank_map, dict):
            return 0
        merged = 0
        for key, code in incoming_bank_map.items():
            clean_key = str(key).strip()
            clean_code = str(code).strip()
            if clean_key and clean_code and clean_key not in self.bank_map:
                self.bank_map.setdefault(clean_key, clean_code)
                merged += 1
        return merged

    def import_from(self, input_path: Path) -> dict[str, int]:
        """Dışarıdan bir hafıza JSON dosyasını mevcut hafızayla birleştirir."""
        incoming = json.loads(input_path.read_text(encoding="utf-8"))
        if not isinstance(incoming, dict):
            raise ValueError("Geçersiz hafıza JSON biçimi.")
        merged_mappings = 0
        raw_mappings = incoming.get("mappings", {})
        if not isinstance(raw_mappings, dict):
            raise ValueError("Geçersiz hafıza mappings biçimi.")
        for key, inc_entry in raw_mappings.items():
            if not isinstance(inc_entry, dict):
                continue
            target = self.mappings.setdefault(
                key,
                {"account_code": "", "counts": {}, "directions": {}, "source": "import"},
            )
            self._merge_positive_counts(target["counts"], inc_entry.get("counts", {}))
            self._merge_positive_counts(target["directions"], inc_entry.get("directions", {}))
            if target["counts"]:
                target["account_code"] = max(target["counts"], key=lambda c: target["counts"][c])
            self._index_mapping_key(key)
            merged_mappings += 1

        merged_files = 0
        raw_files = incoming.get("ingested_files", {})
        if isinstance(raw_files, dict):
            for sha, rec in raw_files.items():
                if sha not in self.ingested_files and isinstance(rec, dict):
                    self.ingested_files[sha] = rec
                    merged_files += 1
        merged_bank_map = self._merge_bank_map(incoming.get("bank_map", {}))
        return {
            "mappings": merged_mappings,
            "ingested_files": merged_files,
            "bank_map": merged_bank_map,
        }
