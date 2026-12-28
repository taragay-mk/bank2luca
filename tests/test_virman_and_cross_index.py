"""İki turlu çapraz ekstre virman indeksi, FX sonek zinciri ve kursuz FX testleri (sentetik)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from bank2luca.chart import ChartOfAccounts
from bank2luca.cli import _build_auto_cross_index
from bank2luca.memory import MemoryStore
from bank2luca.models import AccountInfo, StatementRow
from bank2luca.normalization import extract_account_ref_suffixes
from bank2luca.pipeline import (
    IntraCompanyTransferRegistry,
    build_cross_statement_index,
    parse_statement_file,
    run_statement_pipeline,
)
from bank2luca.rules_engine import RulesEngine, match_generic_accounting_rule
from bank2luca.virman_index import CrossStatementIndex
from bank2luca.workspace import WorkspacePaths, load_profile


def test_ambiguous_virman_rule_returns_none_instead_of_lazy_fallback() -> None:
    """Karşı 102.* çözülemeyen `kurumsal_virman` kuralı tembel 999.99.999 mesajı üretmez."""
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Banka A TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="Banka B TRY", currency="TRY"),
        ]
    )
    engine = RulesEngine.from_workspace()
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 29),
        description="Hesaplar arası virman",
        amount=Decimal("-5000.00"),
        direction="out",
        currency="TRY",
    )
    assert engine.match(row, chart=chart) is None

    # chart.match_counterpart() tek başına çağrıldığında da "cari hesaba mahsuben" soyulmalı
    cari_chart = ChartOfAccounts(
        [AccountInfo(code="320.01.001", name="DELTA DEMIR LTD. STI.", currency="TRY")]
    )
    dec = cari_chart.match_counterpart(
        "CARİ HESABA MAHSUBEN DELTA DEMİR LTD. ŞTİ.",
        direction="out",
    )
    assert dec is not None
    assert dec.account_code == "320.01.001"
    assert dec.source == "chart"


def test_two_pass_cross_statement_virman_resolves_and_skips_duplicate(tmp_path: Path) -> None:
    """İki turlu çapraz indeks: 1. ekstre 102.02.0001 yazar, 2. ekstre mükerrer atlar."""
    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.0001", name="Banka A TRY", currency="TRY"),
            AccountInfo(code="102.02.0001", name="Banka B TRY", currency="TRY"),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)

    s1 = tmp_path / "banka_a.csv"
    s1.write_text(
        "Tarih;Açıklama;Evrak No;Tutar\n15.08.2026;ORNEK TRANSFER;EVR-77;-25.000,00\n",
        encoding="utf-8-sig",
    )
    s2 = tmp_path / "banka_b.csv"
    s2.write_text(
        "Tarih;Açıklama;Evrak No;Tutar\n15.08.2026;ORNEK TRANSFER;EVR-77;25.000,00\n",
        encoding="utf-8-sig",
    )
    prof = load_profile("signed_amount", workspace=ws)
    cross_idx = build_cross_statement_index(
        [
            ("102.01.0001", parse_statement_file(s1, prof), s1.name),
            ("102.02.0001", parse_statement_file(s2, prof), s2.name),
        ]
    )
    registry = IntraCompanyTransferRegistry()

    r1 = run_statement_pipeline(
        statement_path=s1,
        profile=prof,
        workspace=ws,
        bank_account_code="102.01.0001",
        virman_registry=registry,
        cross_statement_index=cross_idx,
    )
    r2 = run_statement_pipeline(
        statement_path=s2,
        profile=prof,
        workspace=ws,
        bank_account_code="102.02.0001",
        virman_registry=registry,
        cross_statement_index=cross_idx,
    )

    assert r1.voucher_line_count == 2
    assert r1.skipped_virman_count == 0
    wb1 = load_workbook(r1.luca_output_path)
    ws1 = wb1[wb1.sheetnames[0]]
    codes1 = {ws1.cell(row=2, column=4).value, ws1.cell(row=3, column=4).value}
    assert codes1 == {"102.01.0001", "102.02.0001"}

    assert r2.voucher_line_count == 0
    assert r2.skipped_virman_count == 1
    rwb2 = load_workbook(r2.review_report_path)
    rws2 = rwb2["Inceleme_Raporu"]
    note = str(rws2.cell(row=2, column=13).value)
    assert "Mükerrer şirket içi virman atlandı" in note
    assert "banka_a.csv / 102.01.0001" in note


def test_generic_fx_and_virman_suffix_chain_a_b_c() -> None:
    """Sentetik hesap/sonek/tutar*kur ile banka-bağımsız (a), (b), (c) çözümleme zinciri."""
    s1 = extract_account_ref_suffixes("1234-9876543")
    assert "543" in s1 and "6543" in s1 and "876543" in s1
    s2 = extract_account_ref_suffixes("9999888877776666")
    assert "6666" in s2 and "776666" in s2
    assert "567" in extract_account_ref_suffixes("TR00*567")

    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.10.0001",
                name="Demo Banka TRY 567",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.10.0002",
                name="Demo Banka TRY 6666",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.10.0003",
                name="Demo Banka USD 1111",
                currency="USD",
                currency_explicit=True,
            ),
        ]
    )

    # (a) cross_statement_index: USD * kur ~= TRY karşı bacak (<= 0.05 TL)
    fx_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 20),
        description="DÖVİZ SATIŞI 100 USD",
        amount=Decimal("-100.00"),
        direction="out",
        currency="USD",
        exchange_rate=Decimal("40.1234"),
    )
    try_leg = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 20),
        description="Döviz satış TL karşılığı",
        amount=Decimal("4012.34"),
        direction="in",
        currency="TRY",
    )
    cross_idx = build_cross_statement_index([("102.10.0002", [try_leg], "demo_try.csv")])
    hit_a = cross_idx.find_counter_leg("102.10.0003", fx_row)
    assert hit_a is not None and hit_a.bank_code == "102.10.0002"
    dec_a = match_generic_accounting_rule(
        fx_row,
        chart,
        bank_account_code="102.10.0003",
        opposite_102_code=hit_a.bank_code,
    )
    assert dec_a is not None and dec_a.account_code == "102.10.0002"

    # (b) Hesap no / sonek eşleşmesi (9999888877776666 -> 102.10.0002, TR00*567 -> 102.10.0001)
    fx_long = StatementRow(
        row_index=3,
        txn_date=date(2026, 8, 21),
        description="DÖVİZ SATIŞI 9999888877776666 nolu hesaba",
        amount=Decimal("-50.00"),
        direction="out",
        currency="USD",
    )
    dec_b1 = match_generic_accounting_rule(fx_long, chart, bank_account_code="102.10.0003")
    assert dec_b1 is not None and dec_b1.account_code == "102.10.0002"

    fx_mask = StatementRow(
        row_index=4,
        txn_date=date(2026, 8, 21),
        description="DÖVİZ SATIŞI TR00*567",
        amount=Decimal("-50.00"),
        direction="out",
        currency="USD",
    )
    dec_b2 = match_generic_accounting_rule(fx_mask, chart, bank_account_code="102.10.0003")
    assert dec_b2 is not None and dec_b2.account_code == "102.10.0001"

    # (c) Aynı bankada yalnızca 1 adet açık karşı-döviz 102.* varsa onu seçer
    single_pair_chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.20.0001",
                name="Freedom Bank TRY",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.20.0002",
                name="Freedom Bank USD",
                currency="USD",
                currency_explicit=True,
            ),
        ]
    )
    fx_plain = StatementRow(
        row_index=5,
        txn_date=date(2026, 8, 22),
        description="DÖVİZ SATIŞI",
        amount=Decimal("-200.00"),
        direction="out",
        currency="USD",
    )
    dec_c = match_generic_accounting_rule(
        fx_plain,
        single_pair_chart,
        bank_account_code="102.20.0002",
    )
    assert dec_c is not None and dec_c.account_code == "102.20.0001"


def test_pass1_cross_index_applies_bank_currency_fallback_and_caches_rows(
    tmp_path: Path,
) -> None:
    """1. tur çapraz indeks mizan 102.* döviz bilgisini uygulayıp satırları önbellekler."""
    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.0001",
                name="Demo Banka USD 123456",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.02.0001",
                name="Baska Banka TRY 654321",
                currency="TRY",
                currency_explicit=True,
            ),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)
    memory = MemoryStore(ws.memory_path)

    # Ekstrede para birimi sütunu yok, tutar ham USD (100,00)
    usd_stmt = tmp_path / "demo_usd_123456.csv"
    usd_stmt.write_text(
        "Tarih;Açıklama;Tutar\n20.08.2026;ORNEK TRANSFER;-100,00\n",
        encoding="utf-8-sig",
    )
    cross_idx, parsed_cache = _build_auto_cross_index(
        [usd_stmt],
        ws,
        chart,
        memory,
        configured_code="102.01.0001",
        profile_override="signed_amount",
        booked_ledger=None,
        force_flag=True,
    )
    assert usd_stmt in parsed_cache
    cached_rows, cached_warnings = parsed_cache[usd_stmt]
    assert len(cached_rows) == 1
    assert cached_rows[0].currency == "USD"
    assert any("USD" in w for w in cached_warnings)

    # Aynı tutarlı (100,00) TRY hareketi USD hareketiyle yanlış eşleşmemeli
    try_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 20),
        description="TRY transfer",
        amount=Decimal("100.00"),
        direction="in",
        currency="TRY",
    )
    assert cross_idx.find_counter_leg("102.02.0001", try_row) is None


def test_virman_registry_skips_rateless_fx_rows() -> None:
    """Kursuz/TL tutarsız dövizli satırlar IntraCompanyTransferRegistry içine TRY gibi girmez."""
    registry = IntraCompanyTransferRegistry()
    # tl_amount=None verildiğinde kayıt eklenmemeli ve karşı bacak bulunmamalı
    assert (
        registry.check_and_register(
            txn_date=date(2026, 8, 20),
            bank_code="102.01.0001",
            counter_code="102.02.0001",
            tl_amount=None,
            source_file="usd_no_rate.csv",
        )
        is None
    )
    assert (
        registry.find_opposite_102(
            txn_date=date(2026, 8, 20),
            bank_code="102.02.0001",
            tl_amount=Decimal("100.00"),
        )
        is None
    )
    assert (
        registry.check_and_register(
            txn_date=date(2026, 8, 20),
            bank_code="102.02.0001",
            counter_code="102.01.0001",
            tl_amount=Decimal("100.00"),
            source_file="try_stmt.csv",
        )
        is None
    )


def test_own_company_iban_suffix_and_explicit_phrases_resolve_virman() -> None:
    """Maskeli IBAN olmayan kendi `102.*` hesap soneki ve `şirket hesabına` virman çözümü."""
    from bank2luca.rules_engine import match_self_company_virman

    own = "ORNEK HOLDING DEMIR A.S."
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.0001", name="112233 Alternatifbank TL", currency="TRY"),
            AccountInfo(
                code="102.01.1001",
                name="445566 Alternatifbank USD",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(code="102.02.0001", name="Anadolubank TRY", currency="TRY"),
        ]
    )

    # 1) TR00...445566 (maskeli IBAN etiketi yok, hesap adında sadece 445566 var)
    row_iban = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 28),
        description=(
            "ORNEK HOLDING DEMIR ANONIM SIRKETI "
            "TR00 0012 4000 0000 0000 4455 66 nolu hesabından "
            "TR00 0012 4000 0000 0000 1122 33 nolu hesabına"
        ),
        amount=Decimal("100000.00"),
        direction="in",
        currency="TRY",
    )
    d1 = match_self_company_virman(
        row_iban, chart, own_company_name=own, bank_account_code="102.01.0001"
    )
    assert d1 is not None and d1.account_code == "102.01.1001"

    # 2) `şirket hesabına` + hedef TCMB banka adı (Anadolubank)
    row_bank = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 29),
        description=(
            "şirket hesabına ORNEK HOLDING DEMIR ANONIM SIRKETI hesabından Anadolubank hesabına"
        ),
        amount=Decimal("-5000.00"),
        direction="out",
        currency="TRY",
    )
    d2 = match_self_company_virman(
        row_bank, chart, own_company_name=own, bank_account_code="102.01.0001"
    )
    assert d2 is not None and d2.account_code == "102.02.0001"


def test_proven_cross_index_or_own_iban_ignores_noisy_counterparty() -> None:
    """Kanıtlı karşı `102.*` veya kendi IBAN'ı gürültülü counterparty yüzünden engellenmez."""
    from bank2luca.rules_engine import match_self_company_virman

    own = "ORNEK HOLDING DEMIR A.S."
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.0001", name="Alternatifbank TRY 112233", currency="TRY"),
            AccountInfo(code="102.01.0002", name="Alternatifbank TRY 445566", currency="TRY"),
            AccountInfo(code="102.02.0001", name="Anadolubank TRY 778899", currency="TRY"),
        ]
    )

    # (a) Karşı 102.* çapraz indeksten kanıtlıyken gürültülü counterparty (ör. şube/dosya etiketi)
    #     eşleşmeyi bozmaz.
    row_cross = StatementRow(
        row_index=1,
        txn_date=date(2026, 6, 26),
        description="PARA ISTEME VIRMAN DOSYA 2026/1234",
        amount=Decimal("28000.00"),
        direction="in",
        currency="TRY",
        counterparty="GURULTULU SUBE ETIKETI",
    )
    d_cross = match_self_company_virman(
        row_cross,
        chart,
        own_company_name=own,
        bank_account_code="102.01.0001",
        opposite_102_code="102.01.0002",
    )
    assert d_cross is not None and d_cross.account_code == "102.01.0002"

    # (b1) Her iki IBAN da kendi 102.* hesaplarımızsa gürültülü counterparty engellemez.
    row_own_iban = StatementRow(
        row_index=2,
        txn_date=date(2026, 9, 22),
        description=(
            "VIRMAN TR00 0012 4000 0000 0000 4455 66 hesabından "
            "TR00 0012 4000 0000 0000 1122 33 hesabına"
        ),
        amount=Decimal("-95000.00"),
        direction="out",
        currency="TRY",
        counterparty="ALTERNATIFBANK SUBE MERKEZ",
    )
    d_iban = match_self_company_virman(
        row_own_iban,
        chart,
        own_company_name=own,
        bank_account_code="102.01.0001",
    )
    assert d_iban is not None and d_iban.account_code == "102.01.0002"

    # Ancak 3. parti IBAN varsa veya hariç tutma sinyali varsa (ör. MAAŞ) asla virman olmaz.
    row_third_party = StatementRow(
        row_index=3,
        txn_date=date(2026, 9, 22),
        description="VIRMAN TR00 0099 0000 0000 9999 8888 77 hesabına",
        amount=Decimal("-1000.00"),
        direction="out",
        currency="TRY",
        counterparty="DENEME TICARET",
    )
    assert (
        match_self_company_virman(
            row_third_party,
            chart,
            own_company_name=own,
            bank_account_code="102.01.0001",
            opposite_102_code="102.02.0001",
        )
        is None
    )

    row_salary = StatementRow(
        row_index=4,
        txn_date=date(2026, 9, 22),
        description="MAAS ODEMESI",
        amount=Decimal("-28000.00"),
        direction="out",
        currency="TRY",
        counterparty="DENEME PERSONEL",
    )
    assert (
        match_self_company_virman(
            row_salary,
            chart,
            own_company_name=own,
            bank_account_code="102.01.0001",
            opposite_102_code="102.01.0002",
        )
        is None
    )


def test_cross_index_fx_row_matches_booked_try_ledger_within_3_percent() -> None:
    """e-Defter/Yevmiye TRY kaydı ile dövizli ekstre %3 kur farkına kadar eşleşir."""
    from bank2luca.booked_ledger import BookedEntry

    index = CrossStatementIndex()
    index.add_booked_entries(
        [
            BookedEntry(
                account_code="102.08.1001",
                entry_date=date(2026, 9, 23),
                direction="out",
                amount_tl=Decimal("456547.02"),
                source_file="demo-edefter.zip",
                entry_no="1001",
            )
        ]
    )
    fx_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 9, 23),
        description="SWIFT GELEN",
        amount=Decimal("9351.62"),
        direction="in",
        currency="USD",
        exchange_rate=Decimal("48.7323"),  # 455.725,95 TL (%0.18 fark)
    )
    hit = index.find_counter_leg("102.06.1002", fx_row)
    assert hit is not None and hit.bank_code == "102.08.1001"

    # %3'ün üzerindeki fark (%5) eşleşmemeli
    fx_far = StatementRow(
        row_index=2,
        txn_date=date(2026, 9, 23),
        description="SWIFT GELEN",
        amount=Decimal("9351.62"),
        direction="in",
        currency="USD",
        exchange_rate=Decimal("46.0000"),  # ~430.174 TL (~%5.8 fark)
    )
    assert index.find_counter_leg("102.06.1002", fx_far) is None

    # TRY↔TRY eşleşmede esneklik uygulanmaz (0,05 TL üstü reddedilir)
    try_row = StatementRow(
        row_index=3,
        txn_date=date(2026, 9, 23),
        description="TRY transfer",
        amount=Decimal("455725.95"),
        direction="in",
        currency="TRY",
    )
    assert index.find_counter_leg("102.06.0001", try_row) is None


def test_group_sum_split_transfer_matches_booked_331_and_cross_102_with_zero_llm(
    tmp_path: Path,
) -> None:
    """Aynı gün 3×100k + 1×50k = 350k parçalı transfer tekil 331/102'ye 0 LLM bağlanır."""
    from bank2luca.booked_ledger import BookedEntry, BookedLedgerIndex
    from bank2luca.models import UNMATCHED_FALLBACK_CODE, JournalEntry, MatchDecision
    from bank2luca.pipeline import run_statement_pipeline
    from bank2luca.virman_index import resolve_group_sum_matches

    # 1) BookedLedgerIndex: tekil 331.* (Borç 350.000 TL) -> 4 parçalı banka çıkışı (0 LLM)
    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="ORNEK BANKA TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="IKINCI BANKA TRY", currency="TRY"),
            AccountInfo(code="331.01.001", name="ORTAKLARA BORCLAR", currency="TRY"),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)

    booked = BookedLedgerIndex()
    booked.add_journal_entries(
        [
            JournalEntry(
                entry_no="5001",
                entry_date=date(2026, 9, 15),
                account_code="331.01.001",
                account_name="ORTAKLARA BORCLAR",
                description="Ortak odemesi",
                debit=Decimal("350000.00"),
                credit=Decimal("0.00"),
                source="demo-yevmiye.xlsx",
            ),
            JournalEntry(
                entry_no="5001",
                entry_date=date(2026, 9, 15),
                account_code="102.01.001",
                account_name="ORNEK BANKA TRY",
                description="Ortak odemesi",
                debit=Decimal("0.00"),
                credit=Decimal("350000.00"),
                source="demo-yevmiye.xlsx",
            ),
        ]
    )

    stmt = tmp_path / "parcali_fast.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "15.09.2026;ORNEK ORTAK ODEMESI FAST;-100.000,00",
                "15.09.2026;ORNEK ORTAK ODEMESI FAST;-100.000,00",
                "15.09.2026;ORNEK ORTAK ODEMESI FAST;-100.000,00",
                "15.09.2026;ORNEK ORTAK ODEMESI FAST;-50.000,00",
            ]
        ),
        encoding="utf-8-sig",
    )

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

    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws),
        workspace=ws,
        bank_account_code="102.01.001",
        llm_client=_FailIfCalledLlm(),  # type: ignore[arg-type]
        booked_ledger=booked,
        include_booked=True,
    )
    assert res.llm_used == 0
    assert res.unmatched_count == 0
    assert res.review_count == 4
    rev_wb = load_workbook(res.review_report_path)
    rev_ws = rev_wb["Inceleme_Raporu"]
    for row_idx in range(2, 6):
        assert rev_ws.cell(row=row_idx, column=8).value == "331.01.001"
        assert rev_ws.cell(row=row_idx, column=9).value == "ORTAKLARA BORCLAR"
        assert rev_ws.cell(row=row_idx, column=12).value == "EVET"
        note = str(rev_ws.cell(row=row_idx, column=13).value)
        assert "Aynı gün grup toplamı eşleşmesi (4 parça = 350.000,00 TRY)" in note

    # 2) CrossStatementIndex: diğer bankada tekil 102.02.001 bacağıyla eşleşme
    cross = CrossStatementIndex()
    cross.add_booked_entries(
        [
            BookedEntry(
                account_code="102.02.001",
                entry_date=date(2026, 9, 16),
                direction="in",
                amount_tl=Decimal("250000.00"),
                source_file="ikinci_banka.csv",
            )
        ]
    )
    split_rows = [
        (
            StatementRow(
                row_index=i,
                txn_date=date(2026, 9, 15),
                description="DENEME PARCALI AKTARIM",
                amount=amt,
                direction="out",
                currency="TRY",
            ),
            MatchDecision(
                account_code=UNMATCHED_FALLBACK_CODE,
                source="unmatched",
                confidence=0.0,
                reason="unmatched",
                review_required=True,
            ),
        )
        for i, amt in enumerate((Decimal("-100000.00"), Decimal("-150000.00")), start=1)
    ]
    resolved_cross = resolve_group_sum_matches(
        split_rows,
        "102.01.001",
        chart=chart,
        cross_statement_index=cross,
    )
    assert all(d.account_code == "102.02.001" for _, d in resolved_cross)
    assert all(d.review_required is True for _, d in resolved_cross)
    assert all(
        "Aynı gün grup toplamı eşleşmesi (2 parça = 250.000,00 TRY)" in d.reason
        for _, d in resolved_cross
    )

    # 3) Eşleşme yok veya belirsiz (iki farklı 331.* aynı toplamda) -> 999.99.999 kalır
    no_match = resolve_group_sum_matches(
        split_rows,
        "102.01.001",
        chart=chart,
        booked_ledger=BookedLedgerIndex(),
    )
    assert all(d.account_code == UNMATCHED_FALLBACK_CODE for _, d in no_match)

    ambig_ledger = BookedLedgerIndex()
    ambig_ledger.add_counter_entry(
        BookedEntry(
            account_code="331.01.001",
            entry_date=date(2026, 9, 15),
            direction="in",
            amount_tl=Decimal("250000.00"),
        )
    )
    ambig_ledger.add_counter_entry(
        BookedEntry(
            account_code="331.01.002",
            entry_date=date(2026, 9, 15),
            direction="in",
            amount_tl=Decimal("250000.00"),
        )
    )
    ambig_res = resolve_group_sum_matches(
        split_rows,
        "102.01.001",
        chart=chart,
        booked_ledger=ambig_ledger,
    )
    assert all(d.account_code == UNMATCHED_FALLBACK_CODE for _, d in ambig_res)
