"""Çalışma alanı (workspace) dizin yapısı ve profil/yapılandırma yönetimi."""

from __future__ import annotations

import os
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bank2luca.assets import get_asset_text, list_builtin_profiles, load_profile_data
from bank2luca.models import ProfileConfig, ProfileMode


@dataclass(frozen=True)
class WorkspacePaths:
    """Bir müşteri/çalışma klasörü altındaki standart bank2luca yolları."""

    root: Path
    data_dir: Path
    output_dir: Path
    profiles_dir: Path
    rules_dir: Path
    memory_path: Path
    accounts_cache_path: Path
    tcmb_cache_path: Path
    local_rules_path: Path

    @classmethod
    def from_root(cls, root: Path) -> WorkspacePaths:
        """Kök dizinden tüm standart alt yolları türetir."""
        resolved = root.resolve()
        data_dir = resolved / "data"
        return cls(
            root=resolved,
            data_dir=data_dir,
            output_dir=resolved / "output",
            profiles_dir=resolved / "profiles",
            rules_dir=resolved / "rules",
            memory_path=data_dir / "memory.json",
            accounts_cache_path=data_dir / "accounts_cache.json",
            tcmb_cache_path=data_dir / "tcmb_rates_cache.json",
            local_rules_path=resolved / "rules" / "local_rules.toml",
        )

    def ensure_dirs(self) -> None:
        """Gerekli çalışma alanı klasörlerini oluşturur."""
        for folder in (self.data_dir, self.output_dir, self.profiles_dir, self.rules_dir):
            folder.mkdir(parents=True, exist_ok=True)


def profile_from_dict(data: dict[str, Any], fallback_name: str = "standard") -> ProfileConfig:
    """TOML sözlüğünden `ProfileConfig` nesnesi oluşturur."""
    mode_raw = str(data.get("mode", "split_columns")).strip().lower()
    mode: ProfileMode = "signed_amount" if mode_raw == "signed_amount" else "split_columns"
    raw_columns = data.get("columns", {})
    columns: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_columns, dict):
        for key, value in raw_columns.items():
            if isinstance(value, list):
                columns[str(key)] = tuple(str(item) for item in value if str(item).strip())
            elif isinstance(value, str) and value.strip():
                columns[str(key)] = (value.strip(),)

    date_formats = tuple(
        str(fmt)
        for fmt in data.get("date_formats", ["%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"])
    )
    return ProfileConfig(
        name=str(data.get("name", fallback_name)).strip() or fallback_name,
        description=str(data.get("description", "")).strip(),
        mode=mode,
        encoding=str(data.get("encoding", "utf-8-sig")).strip() or "utf-8-sig",
        delimiter=str(data.get("delimiter", ";")) or ";",
        skip_rows=int(data.get("skip_rows", 0)),
        date_formats=date_formats,
        default_currency=str(data.get("default_currency", "TRY")).strip().upper() or "TRY",
        bank_account_code=str(data.get("bank_account_code", "")).strip(),
        debit_is_inflow=bool(data.get("debit_is_inflow", True)),
        positive_is_inflow=bool(data.get("positive_is_inflow", True)),
        columns=columns,
    )


def load_profile(
    name_or_path: str | Path, workspace: WorkspacePaths | None = None
) -> ProfileConfig:
    """Profili dosya yolundan, çalışma alanı `profiles/` veya gömülü varlıklardan yükler."""
    candidate = Path(name_or_path)
    if candidate.is_file():
        data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        return profile_from_dict(data, fallback_name=candidate.stem)

    name = str(name_or_path).strip()
    if workspace is not None:
        ws_file = workspace.profiles_dir / (name if name.endswith(".toml") else f"{name}.toml")
        if ws_file.is_file():
            data = tomllib.loads(ws_file.read_text(encoding="utf-8"))
            return profile_from_dict(data, fallback_name=ws_file.stem)

    data = load_profile_data(name)
    return profile_from_dict(data, fallback_name=name)


def atomic_write_text(target: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Hedef dosyaya aynı dizinde benzersiz geçici dosya üzerinden atomik yazım yapar."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        tmp_path.replace(target)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


_atomic_write_text = atomic_write_text


def init_profile_file(
    workspace: WorkspacePaths,
    profile_name: str,
    base_profile: str = "standard",
    bank_account_code: str = "",
    output_path: Path | None = None,
) -> Path:
    """Gömülü profil şablonunu çalışma alanına kopyalayarak özelleştirilebilir TOML üretir."""
    clean_base = base_profile.strip()
    if clean_base.endswith(".toml"):
        clean_base = clean_base[:-5]
    if clean_base not in list_builtin_profiles():
        choices = ", ".join(list_builtin_profiles())
        raise ValueError(f"Geçersiz temel profil: {clean_base!r}. Seçenekler: {choices}")

    clean_name = profile_name.strip()
    if not clean_name:
        raise ValueError("Profil adı boş olamaz.")
    filename = clean_name if clean_name.endswith(".toml") else f"{clean_name}.toml"
    if output_path is None:
        if (
            "/" in filename
            or "\\" in filename
            or Path(filename).name != filename
            or ".." in Path(filename).parts
        ):
            raise ValueError(f"Geçersiz profil adı: {profile_name!r}")
        profiles_root = workspace.profiles_dir.resolve()
        target = (profiles_root / filename).resolve()
        if not target.is_relative_to(profiles_root):
            raise ValueError(f"Geçersiz profil adı: {profile_name!r}")
    else:
        target = output_path
    target.parent.mkdir(parents=True, exist_ok=True)

    template = get_asset_text("assets", "profiles", f"{clean_base}.toml")
    stem = filename[:-5]
    lines: list[str] = []
    for line in template.splitlines():
        if line.startswith("name = "):
            lines.append(f'name = "{stem}"')
        elif line.startswith("bank_account_code = "):
            lines.append(f'bank_account_code = "{bank_account_code.strip()}"')
        else:
            lines.append(line)
    _atomic_write_text(target, "\n".join(lines) + "\n")
    return target
