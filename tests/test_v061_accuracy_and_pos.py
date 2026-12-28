"""v0.6.1 canlı kalite düzeltmeleri için %100 sentetik regresyon test paketi."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from bank2luca.booked_ledger import BookedLedgerIndex
from bank2luca.chart import ChartOfAccounts
from bank2luca.cli import main
from bank2luca.llm_client import DEFAULT_SYSTEM_PROMPT
from bank2luca.llm_guards import validate_post_llm_decision, violates_cari_name_match
from bank2luca.models import AccountInfo, JournalEntry, MatchDecision, StatementRow
from bank2luca.normalization import tokens_match_fuzzy
from bank2luca.pipeline import run_statement_pipeline
from bank2luca.rules_engine import (
    load_effective_virman_tags,
    match_generic_accounting_rule,
    match_self_company_virman,
)
from bank2luca.sanitizer import is_same_core_entity
from bank2luca.workspace import WorkspacePaths, load_profile


class _FailIfCalledLlm:
    warning = ""
    llm_calls = 0
    llm_prompt_tokens = 0
    llm_completion_tokens = 0
    llm_total_tokens = 0

    def reset_stats(self) -> None:
        return None

    def suggest_account(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("LLM çağrılmamalıydı!")


def test_1_include_booked_keeps_booked_ledger_for_cross_virman(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """(1) `--include-booked` olsa bile `booked_ledger` kurulur; çapraz 102 virman çözülür."""
    import openpyxl

    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()

    mizan_wb = openpyxl.Workbook()
    m_ws = mizan_wb.active
    m_ws.append(["HESAP KODU", "HESAP ADI", "BORÇ", "ALACAK"])
    m_ws.append(["102.01.001", "VakıfBank TRY", 0, 0])
    m_ws.append(["102.02.001", "Akbank TRY", 0, 0])
    mizan_wb.save(tmp_path / "mizan.xlsx")

    yev_wb = openpyxl.Workbook()
    y_ws = yev_wb.active
    y_ws.append(["Fiş No", "Tarih", "Hesap Kodu", "Hesap Adı", "Açıklama", "Borç", "Alacak"])
    y_ws.append(["1001", "10.12.2026", "102.02.001", "Akbank TRY", "Virman", 50000, 0])
    y_ws.append(["1001", "10.12.2026", "102.01.001", "VakıfBank TRY", "Virman", 0, 50000])
    yev_wb.save(tmp_path / "yevmiye.xlsx")

    stmt = tmp_path / "vakifbank.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n10.12.2026;HESAP AKTARIMI;-50.000,00\n",
        encoding="utf-8-sig",
    )

    captured_booked: list[BookedLedgerIndex | None] = []
    from bank2luca import cli as cli_mod

    orig_run = cli_mod._run_pipeline_with_progress

    def spy_run(**kwargs):
        captured_booked.append(kwargs.get("booked_ledger"))
        return orig_run(**kwargs)

    monkeypatch.setattr(cli_mod, "_run_pipeline_with_progress", spy_run)
    monkeypatch.chdir(tmp_path)
    code = main(
        [
            "run",
            str(stmt),
            "-p",
            "signed_amount",
            "-b",
            "102.01.001",
            "-c",
            str(tmp_path / "mizan.xlsx"),
            "--include-booked",
            "--no-llm",
            "--no-tcmb",
            "--force",
        ]
    )
    assert code == 0
    assert captured_booked and captured_booked[0] is not None
    assert len(captured_booked[0]) > 0


def test_2_lead_token_required_and_fat_tahs_bill_abbreviations() -> None:
    """(2) İlk kelime eşleşmeden sektör kelimeleriyle cari eşleşmez; fat tahs çalışır."""
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="320.01.001",
                name="YILDIZ DEMIR KOMUR INSAAT NAKLIYE LTD. STI.",
                currency="TRY",
            ),
            AccountInfo(
                code="320.02.001",
                name="ORNEKCELL ILETISIM HIZMETLERI A.S.",
                currency="TRY",
            ),
        ]
    )
    # Sondaki 4/5 sektör kelimesi tutsa bile ilk kelime (YILDIZ != BASKA) tutmuyorsa eşleşmez.
    assert (
        chart.match_counterpart(
            "BASKA DEMIR KOMUR INSAAT NAKLIYE ODEME",
            direction="out",
        )
        is None
    )
    # `fat tahs` ve `fat odeme` kısaltmaları 0 LLM ile fatura kurumunu bulur.
    bill1 = chart.match_counterpart("ORNEKCELL Mobil Fat Tahs", direction="out")
    assert bill1 is not None and bill1.account_code == "320.02.001"
    bill2 = chart.match_counterpart("ORNEKCELL Kurumsal Fat Odeme", direction="out")
    assert bill2 is not None and bill2.account_code == "320.02.001"


def test_3_single_char_typo_tolerance() -> None:
    """(3) Tek-harf yazım hatası (`lojistik`/`lojsstik`, `grup`/`grub`, `metal`/`metla`) eşleşir."""
    assert tokens_match_fuzzy("lojistik", "lojsstik") is True
    assert tokens_match_fuzzy("grup", "grub") is True
    assert tokens_match_fuzzy("metal", "metla") is True
    assert tokens_match_fuzzy("demir", "demet") is False

    assert (
        is_same_core_entity(
            "ORNEK METLA LOJSSTIK GRUB A.S.",
            "ORNEK METAL LOJISTIK GRUP A.S.",
        )
        is True
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 10),
        description="ORNEK METLA GRUB FT ODEMESI",
        amount=Decimal("-1000.00"),
        direction="out",
    )
    assert (
        violates_cari_name_match(
            row,
            "320.01.001",
            "ORNEK METAL GRUP A.S.",
            own_company_name="",
        )
        is False
    )


def test_4_icra_dairesi_blocks_virman_and_maps_to_369_both_directions() -> None:
    """(4) İcra dairesi/müdürlüğü asla 102 virman olmaz; out/in 369.* icra hesabına gider."""
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VakıfBank TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="Akbank TRY", currency="TRY"),
            AccountInfo(code="369.01.001", name="Personel İcra Kesintileri", currency="TRY"),
        ]
    )
    row_out = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 11),
        description="ORNEK ICRA DAIRESI PARA ISTEME AKTARIMI",
        amount=Decimal("-12500.00"),
        direction="out",
    )
    row_in = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 11),
        description="ORNEK ICRA MUDURLUGU PARA AKTARIMI IADESI",
        amount=Decimal("2500.00"),
        direction="in",
    )
    for row in (row_out, row_in):
        assert (
            match_self_company_virman(
                row,
                chart,
                own_company_name="ORNEK A.S.",
                bank_account_code="102.01.001",
                opposite_102_code="102.02.001",
            )
            is None
        )
        dec = match_generic_accounting_rule(row, chart, bank_account_code="102.01.001")
        assert dec is not None
        assert dec.account_code == "369.01.001"
        assert dec.rule_id == "payroll_icra_369"


def test_5_fx_deal_fallback_picks_unique_same_bank_vadesiz_tl() -> None:
    """(5) Döviz satış/alışta vadeli+vadesiz TL varken tekil Vadesiz TL 102.* seçilir."""
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.1001",
                name="VakıfBank USD",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(code="102.01.0001", name="VakıfBank Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.01.0002", name="VakıfBank Vadeli TL", currency="TRY"),
        ]
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 12),
        description="DOVIZ SATIS Kur: 49,5000",
        amount=Decimal("-1000.00"),
        direction="out",
        currency="USD",
        exchange_rate=Decimal("49.50"),
    )
    dec = match_generic_accounting_rule(row, chart, bank_account_code="102.01.1001")
    assert dec is not None
    assert dec.account_code == "102.01.0001"
    assert dec.review_required is True
    assert dec.rule_id == "fx_exchange_102"


def test_6_insurance_cancel_refund_guard_rejects_679_and_prompt_rule() -> None:
    """(6) Poliçe iptal/iadesi (hasar/tazminat yoksa) 679.* / Tazminat hesabına gidemez."""
    assert "679.*" in DEFAULT_SYSTEM_PROMPT
    assert "sigorta acentesi" in DEFAULT_SYSTEM_PROMPT

    chart = ChartOfAccounts(
        [
            AccountInfo(code="679.01.001", name="Diğer Olağandışı Gelirler", currency="TRY"),
            AccountInfo(code="679.02.001", name="Hasar Tazminat Gelirleri", currency="TRY"),
            AccountInfo(code="320.09.001", name="Ornek Sigorta Acentesi", currency="TRY"),
        ]
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 13),
        description="ORNEK SIGORTA POLICE IPTAL IADESI",
        amount=Decimal("4200.00"),
        direction="in",
    )
    bad_679 = MatchDecision(
        account_code="679.01.001",
        account_name="Diğer Olağandışı Gelirler",
        source="llm",
        confidence=0.85,
        reason="gelir",
    )
    assert validate_post_llm_decision(row, bad_679, chart) is None

    # Gerçek hasar tazminatı ise engellenmemeli
    row_claim = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 13),
        description="HASAR TAZMINAT IADESI",
        amount=Decimal("4200.00"),
        direction="in",
    )
    assert validate_post_llm_decision(row_claim, bad_679, chart) is not None


def test_7_guarantee_letter_fee_prefers_780_then_770_and_handles_inflow() -> None:
    """(7) Teminat mektubu / mektupid / gayrinakdi önce 780.*, sonra 770.*; `in` review=True."""
    chart_with_780 = ChartOfAccounts(
        [
            AccountInfo(code="770.02.001", name="Banka Komisyon ve Masrafları", currency="TRY"),
            AccountInfo(code="780.01.001", name="Teminat Mektubu Komisyonları", currency="TRY"),
        ]
    )
    row_out = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 14),
        description="MEKTUPID 555666 MEKTUBU TAHSILAT",
        amount=Decimal("-3200.00"),
        direction="out",
    )
    dec_out = match_generic_accounting_rule(row_out, chart_with_780)
    assert dec_out is not None
    assert dec_out.account_code == "780.01.001"
    assert dec_out.rule_id == "guarantee_letter_fee"
    assert dec_out.review_required is False

    row_in = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 14),
        description="GAYRINAKDI MEKTUBU IADE",
        amount=Decimal("1200.00"),
        direction="in",
    )
    dec_in = match_generic_accounting_rule(row_in, chart_with_780)
    assert dec_in is not None
    assert dec_in.account_code == "780.01.001"
    assert dec_in.review_required is True

    chart_only_770 = ChartOfAccounts(
        [AccountInfo(code="770.02.001", name="Banka Komisyon ve Masrafları", currency="TRY")]
    )
    dec_770 = match_generic_accounting_rule(row_out, chart_only_770)
    assert dec_770 is not None and dec_770.account_code == "770.02.001"


def test_8_pos_sales_bank_scoped_108_and_pos_maintenance_780_zero_llm(tmp_path: Path) -> None:
    """(8) Banka-bazlı POS satış (108.*) ve POS yazılım/donanım bakım (780.* ÖKC) 0 LLM çözülür."""
    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Akbank Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.02.001", name="VakıfBank Vadesiz TL", currency="TRY"),
            AccountInfo(code="108.01.001", name="Akbank POS Alacakları", currency="TRY"),
            AccountInfo(code="108.02.001", name="VakıfBank POS Alacakları", currency="TRY"),
            AccountInfo(
                code="770.02.001",
                name="Banka Komisyon ve Masraf Giderleri",
                currency="TRY",
            ),
            AccountInfo(code="780.01.001", name="ÖKC Hizmet Bedeli", currency="TRY"),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)

    vakif_pos = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 14),
        description="000123456 nolu pos ve batchinin satış işlemleri",
        amount=Decimal("45000.00"),
        direction="in",
    )
    dec_vakif = match_generic_accounting_rule(vakif_pos, chart, bank_account_code="102.02.001")
    assert dec_vakif is not None
    assert dec_vakif.account_code == "108.02.001"
    assert dec_vakif.review_required is False

    dec_akbank = match_generic_accounting_rule(vakif_pos, chart, bank_account_code="102.01.001")
    assert dec_akbank is not None and dec_akbank.account_code == "108.01.001"

    maint_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 14),
        description="000123456 POS Yazılım Donanım Bakım Ücreti",
        amount=Decimal("-1250.00"),
        direction="out",
    )
    dec_maint = match_generic_accounting_rule(maint_row, chart, bank_account_code="102.02.001")
    assert dec_maint is not None
    assert dec_maint.account_code == "780.01.001"
    assert dec_maint.rule_id == "pos_maintenance_fee"
    assert dec_maint.review_required is False

    stmt = tmp_path / "vakif_pos.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "14.12.2026;000123456 nolu pos ve batchinin satış işlemleri;45.000,00",
                "14.12.2026;000123456 POS Yazılım Donanım Bakım Ücreti;-1.250,00",
            ]
        ),
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws),
        workspace=ws,
        bank_account_code="102.02.001",
        llm_client=_FailIfCalledLlm(),  # type: ignore[arg-type]
    )
    assert res.llm_used == 0 and res.matched_count == 2 and res.review_count == 0


def test_9_local_virman_tags_from_local_rules_toml(tmp_path: Path) -> None:
    """(9) `rules/local_rules.toml` içindeki `[virman].tags` tam kelime eşleşmesiyle çalışır."""
    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    ws.local_rules_path.write_text(
        '[virman]\ntags = ["ozelgrup"]\n',
        encoding="utf-8",
    )
    tags = load_effective_virman_tags(ws.local_rules_path)
    assert tags == ("ozelgrup",)
    assert load_effective_virman_tags(None) == ()

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VakıfBank TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="Akbank TRY", currency="TRY"),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)

    booked = BookedLedgerIndex()
    booked.add_journal_entries(
        [
            JournalEntry(
                entry_no="9001",
                entry_date=date(2026, 12, 15),
                account_code="102.02.001",
                account_name="Akbank TRY",
                description="transfer",
                debit=Decimal("75000.00"),
                credit=Decimal("0.00"),
            )
        ]
    )
    stmt = tmp_path / "local_tag.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n15.12.2026;OZELGRUP transferi;-75.000,00\n",
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws),
        workspace=ws,
        bank_account_code="102.01.001",
        booked_ledger=booked,
        include_booked=True,
        llm_client=_FailIfCalledLlm(),  # type: ignore[arg-type]
    )
    assert res.llm_used == 0
    assert res.matched_count == 1
    assert res.unmatched_count == 0
