"""assets.py ve rules_engine.py birim testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from bank2luca.assets import list_builtin_profiles, load_default_rules_data, load_profile_data
from bank2luca.chart import ChartOfAccounts
from bank2luca.models import UNMATCHED_FALLBACK_CODE, AccountInfo, StatementRow
from bank2luca.rules_engine import RulesEngine


def test_builtin_assets_accessible_via_resources() -> None:
    profiles = list_builtin_profiles()
    assert "standard" in profiles
    assert "signed_amount" in profiles

    std = load_profile_data("standard")
    assert std["mode"] == "split_columns"

    signed = load_profile_data("signed_amount")
    assert signed["mode"] == "signed_amount"

    rules_data = load_default_rules_data()
    assert len(rules_data["rules"]) >= 5


def test_missing_profile_raises() -> None:
    with pytest.raises(FileNotFoundError):
        load_profile_data("nonexistent_profile")


def test_rules_engine_matches_default_and_local_override(tmp_path: Path) -> None:
    local_rules = tmp_path / "local_rules.toml"
    local_rules.write_text(
        """
[[rules]]
id = "acme_kira"
name = "Örnek Kira Ödemesi"
priority = 5
direction = "out"
keywords = ["ornek emlak kira"]
account_code = "770.02.001"
confidence = 0.99
review_required = false
""",
        encoding="utf-8",
    )
    engine = RulesEngine.from_workspace(local_rules)

    kira_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 10),
        description="Örnek Emlak Kira Ödemesi",
        amount=Decimal("-15000.00"),
        direction="out",
    )
    decision = engine.match(kira_row)
    assert decision is not None
    assert decision.account_code == "770.02.001"
    assert decision.rule_id == "acme_kira"

    bsmv_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 10),
        description="EFT BSMV Kesintisi",
        amount=Decimal("-12.50"),
        direction="out",
    )
    bsmv_no_chart = engine.match(bsmv_row)
    assert bsmv_no_chart is not None
    assert bsmv_no_chart.account_code == UNMATCHED_FALLBACK_CODE
    assert bsmv_no_chart.review_required is True

    chart = ChartOfAccounts(
        [
            AccountInfo(code="770.01.001", name="Brüt Ücretler"),
            AccountInfo(code="770.02.005", name="Banka Masraf ve Komisyon"),
        ]
    )
    bsmv_dec = engine.match(bsmv_row, chart=chart)
    assert bsmv_dec is not None
    assert bsmv_dec.account_code == "770.02.005"
    assert bsmv_dec.review_required is False

    inflow_bsmv = StatementRow(
        row_index=3,
        txn_date=date(2026, 12, 10),
        description="EFT BSMV İade",
        amount=Decimal("12.50"),
        direction="in",
    )
    # bsmv_komisyon kuralı yalnızca direction = "out" için eşleşir.
    assert engine.match(inflow_bsmv) is None
