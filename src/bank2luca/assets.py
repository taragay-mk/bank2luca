"""Paket içi gömülü TOML varlıklarına (assets) importlib.resources ile erişim."""

from __future__ import annotations

import tomllib
from importlib import resources
from typing import Any

PACKAGE_NAME = "bank2luca"
DEFAULT_RULES_REL = ("assets", "rules", "default_rules.toml")
TCMB_BANKS_REL = ("assets", "tcmb_banks.toml")
PROFILES_DIR_REL = ("assets", "profiles")


def get_asset_text(*parts: str) -> str:
    """`bank2luca` paketi altındaki bir metin varlığını UTF-8 olarak okur."""
    node = resources.files(PACKAGE_NAME)
    for part in parts:
        node = node.joinpath(part)
    return node.read_text(encoding="utf-8")


def load_asset_toml(*parts: str) -> dict[str, Any]:
    """`bank2luca` paketi altındaki bir TOML varlığını sözlük olarak yükler."""
    return tomllib.loads(get_asset_text(*parts))


def load_default_rules_data() -> dict[str, Any]:
    """Gömülü `assets/rules/default_rules.toml` içeriğini döndürür."""
    return load_asset_toml(*DEFAULT_RULES_REL)


def load_tcmb_banks_data() -> dict[str, Any]:
    """Gömülü `assets/tcmb_banks.toml` katılımcı banka listesini döndürür."""
    return load_asset_toml(*TCMB_BANKS_REL)


def list_builtin_profiles() -> list[str]:
    """Gömülü profil adlarını (uzantısız, alfabetik) döndürür."""
    node = resources.files(PACKAGE_NAME)
    for part in PROFILES_DIR_REL:
        node = node.joinpath(part)
    names: list[str] = []
    for entry in node.iterdir():
        if entry.is_file() and entry.name.endswith(".toml"):
            names.append(entry.name[:-5])
    return sorted(names)


def load_profile_data(name: str) -> dict[str, Any]:
    """Gömülü banka ekstresi profilini (`standard`, `signed_amount` vb.) yükler."""
    clean = name.strip()
    if clean.endswith(".toml"):
        clean = clean[:-5]
    available = list_builtin_profiles()
    if clean not in available:
        choices = ", ".join(available)
        raise FileNotFoundError(f"Profil bulunamadı: {clean!r}. Mevcut profiller: {choices}")
    return load_asset_toml(*PROFILES_DIR_REL, f"{clean}.toml")
