# Changelog

All notable changes to `bank2luca` are documented in this file.

## [0.6.14] - 2026-12-29

### Fixed
- `booked_ledger.py`: Simplified `_has_uncertain_unpaired_overlap` to flag **any** `(account, date, direction, amount)` bucket where both an unpaired authoritative ledger entry and an unpaired prior-output entry remain — even when descriptions differ — preventing silent suppression after reworded Luca imports.

### Tests
- `tests/test_v0611_booked_and_reversal_safety.py`: Updated unrelated equal-payments test (`MEHMET` + `ALFA`) to assert `review_count == 2` with `UNCERTAIN_PRIOR_OVERLAP_REASON`, and added `test_reworded_imported_description_flags_review` covering `"OFIS KIRA ODEMESI"` and `"GAMMA LOJISTIK LTD"` reworded imports (230 passing tests).

## [0.6.13] - 2026-12-29

### Fixed
- `booked_ledger.py`: Flag every statement row touching an `(account, date, direction, amount)` bucket where an unpaired authoritative ledger entry and an unpaired prior-output entry coexist without conflicting non-empty distinctive tokens (preventing silent suppression after edited/blank Luca imports) with `review_required=True` and `"Defter ve önceki çıktı eşleştirilemedi (1 veya 2 işlem belirsiz) — banka ekstresi ile kontrol gerekli"`.
- `pipeline.py`, `cli_render.py`: Included flagged `booked` rows in `PipelineResult.review_count` (scanning `[*active_review_items, *booked_decisions]`) and highlighted summary rows with `result.review_count > 0` in bold yellow so the CLI immediately points users to `Inceleme_Raporu.xlsx`.

### Tests
- `tests/test_v0611_booked_and_reversal_safety.py`: Added blank and generic-edited (`"EFT ODEME"`) import regression tests plus `review_count` assertions across ambiguous-tie, proven-distinct, and unique-disambiguation cases (229 passing).

## [0.6.12] - 2026-12-29

### Fixed
- `luca_writer.py`, `booked_ledger.py`: Generated deterministic SHA-256-based `Fiş No` values (`BNK-YYYYMMDD-<6-hex>`, appending `-2`/`-3` only on identical repeats within the same run) so separate same-day runs never collide on `BNK-YYYYMMDD-0001`. Scoped `_auth_voucher_keys` to `(account, entry_date, direction, amount, evrak_no/entry_no)`. Kept `Evrak No` (`document_no`) preserving bank `row.reference`.
- `booked_ledger.py`: Replaced blind `max(authoritative_count, prior_count)` with token-aware pair deduplication (pairing prior outputs to unmatched authoritative entries only by scoped voucher key, shared distinctive tokens, or both-empty fallback) so unrelated equal payments (`MEHMET` vs `ALFA`) remain separate while post-import duplicates are never double-counted.
- `booked_ledger.py`, `pipeline.py`: Updated ambiguous same-amount tie handling to suppress 1 row (preserving net totals) and flag **both** the suppressed and remaining vouchered rows with `review_required=True` (`"Aynı gün/tutarlı belirsiz eşleşme — 1 kayıt atlandı, çift kayıt kontrolü gerekli"`).

### Changed
- `README.md`: Documented SHA-256 skip behavior on unchanged statements and that `--force` disables prior `output/*_luca*.xlsx` filtering for all statements in that run.
- `docs/ARCHITECTURE.md`: Refreshed module line counts/SLOC (`booked_ledger.py`, `pipeline.py`, `luca_writer.py`, `cli.py`, `tabular.py`, and totals) and test count (`228` tests across `34` files).

### Tests
- `tests/test_v0611_booked_and_reversal_safety.py`: Expanded to 9 regression tests covering deterministic `Fiş No` generation & legacy colliding `BNK-20261202-0001` scoping, unrelated equal payments (`MEHMET` + `ALFA`) alongside post-import `ALFA` + `ALFA`, and ambiguous ties (suppress 1 / flag both).
- `tests/golden/expected/*.json`: Refreshed `Fiş No` values only via `UPDATE_GOLDEN=1` (0 changes outside `BNK-*` voucher IDs).

## [0.6.11] - 2026-12-29

### Fixed
- `booked_ledger.py`, `pipeline.py`, `cli.py`: Added prior `output/*_luca*.xlsx` filtering in `BookedLedgerIndex` (initially using `max(authoritative_count, unimported_prior_count)` and `(entry_date, evrak_no/entry_no)` keys; refined to token-aware scoped deduplication in `0.6.12`). Rows suppressed solely via prior output record `"Önceki bank2luca çıktısında mevcut"`.
- `pipeline.py`: Reordered Pass 2 so booked filtering runs **before** `±1` day reversal pairing, ensuring refunds of already-booked payments remain unpaired and are properly vouchered.
- `booked_ledger.py`, `pipeline.py`: Added normalized token-based disambiguation (`resolve_booked_matches`) for same-amount same-day booked matches (tie handling refined to suppress 1 / flag both in `0.6.12`).

### Changed
- `tabular.py`, `luca_writer.py`, `booked_ledger.py`, `reversal_pairs.py`, `virman_index.py`: Moved `quantize_money` from `luca_writer.py` (Layer 5) down to `tabular.py` (Layer 1) with a backwards-compatible re-export (`luca_writer` fan-in reduced from `6` to `3`).
- `reversal_pairs.py`, `docs/ARCHITECTURE.md`: Updated reversal reason wording to `±1 gün` / `±1 day`, reordered the Mermaid flow so Group-Sum Pass 3 precedes LLM fallback, and synced AST-verified fan-in counts (`models`: `22`, `tabular`: `20`, `normalization`: `10`, `luca_writer`: `3`).

### Tests
- `tests/test_v0611_booked_and_reversal_safety.py`: Added 7 initial regression tests covering overlapping cumulative statements, post-import deduplication, booked payment + next-day refund ordering, unique and ambiguous same-amount matching, layering (`luca_writer` not imported by Layer 2/3 modules), and `±1 gün` reversal wording.

## [0.6.10] - 2026-12-28

### Added
- `statement_parser.py`, `pipeline.py`: Add warning-level CSV/XLSX running-balance (`Bakiye`) continuity check (`check_running_balance_continuity`) supporting both chronological and reverse-chronological exports plus net statement continuity.
- `virman_index.py`, `pipeline.py`: Add `IntraCompanyTransferRegistry.find_fx_spread_match()` to flag cross-currency `102 ↔ 102` spot-vs-TCMB spreads (`0.05 < |ΔTL| <= 3%`) for SMMM `646`/`656` review without auto-posting or relaxing `FX_TL_TOLERANCE = 0.05`.

### Fixed
- `tabular.py`: Normalize `\r\n` and `\r` line endings to `\n` in `_decode_csv_text()` so quoted multiline CSV fields behave identically across Windows and POSIX.
- `virman_index.py`: Store `tl_amount` on `CrossStatementEntry` and make `_matches_entry_amount()` symmetric for `TRY ↔ EUR/USD` matching.
- `tcmb.py`: Increase `DEFAULT_MAX_REWIND_DAYS` from `10` to `15` for multi-day Turkish holiday bridges, reject empty valid XML bulletins from caching, and log a warning when lookback exhausts without an open circuit breaker.

### Tests
- `tests/golden/`, `tests/test_golden_e2e.py`: Add `try_420_rows_multisheet` golden test verifying 400-row multi-sheet chunking never splits a 3-line AKPOS voucher across `Luca_Fis_01` and `Luca_Fis_02`.
- `tests/test_v0610_accounting_hardening.py`: Add byte-level CRLF multiline CSV regression test and tests covering balance continuity, TCMB 12-day holiday rewind/empty XML/exhausted warning, and symmetric FX virman matching / `646`/`656` review flagging.

## [0.6.9] - 2026-12-28

### Fixed
- `pdf_reader.py`: Preserve explicit PDF header account currency in `_resolve_anchor_currency()` when a row description mentions another currency (e.g., `"100,00 USD satis"` on a `Para Birimi: TRY` statement).

### Tests
- `tests/golden/`, `tests/test_golden_e2e.py`: Add anonymized, offline golden-file end-to-end `auto` → `verify` suite (pure-Python builders + JSON snapshots, zero binary fixtures) covering TRY XLSX, EUR XLSX (with pre-seeded TCMB cache), CP1254 multiline CSV, and multi-page PDF.

## [0.6.8] - 2026-12-28

### Added
- `memory.py`, `cli.py`, `SECURITY.md`: Add `bank2luca forget <pattern> [--dry-run]` subcommand for KVKK/GDPR local memory erasure (matching `mappings` keys and `bank_map` keys/values case-insensitively) and document local data retention & erasure.

### Security
- `llm_client.py`, `cli.py`: Restrict `http://` Ollama URLs to loopback hosts (`127.0.0.1`, `localhost`, `::1`); require `https://` and explicit `--allow-remote-llm` opt-in (with KVKK/GDPR warning) for remote endpoints.
- `llm_client.py`, `normalization.py`: Never send raw `row.description` in LLM prompts (`sanitize_description(..., strip_iban=True)` fallback when `sanitized_description` is empty), and mask email addresses and Turkish mobile numbers in the LLM-bound path only.
- `workspace.py`: Apply POSIX `0o600` owner-only permissions in `atomic_write_text()` before `replace()` so workspace state files (`data/memory.json`, `data/accounts_cache.json`, exported JSON) are protected on multi-user systems.

### Performance
- `cli.py`, `journal_learner.py`, `booked_ledger.py`, `pipeline.py`, `memory.py`: Share per-run `sha_cache`, `journal_cache`, `muavin_cache`, and preloaded `effective_rules_bundle` across `_cmd_auto` stages to avoid redundant hashing and parsing.
- `pdf_reader.py`: Short-circuit PDF digital-text detection once `MIN_DIGITAL_TEXT_CHARS` is reached.
- `virman_index.py`: Bucket `CrossStatementIndex` by `(direction, txn_date)` and index `IntraCompanyTransferRegistry` by `(min_bank, max_bank, txn_date)` / `(other_bank, txn_date)`.
- `memory.py`: Cache precomputed `frozenset[str]` token sets in `MemoryStore._token_cache` for `_fuzzy_lookup()`.

### Fixed
- `tabular.py`: Retry `cp1254` in `_decode_csv_text()` when UTF-8 decoding fails beyond the initial 64 KiB sample and log a warning when `\ufffd` replacements are required.
- `tcmb.py`: Log a warning when `tcmb_rates_cache.json` cannot be parsed instead of silently returning.

## [0.6.7] - 2026-12-28

### Added
- `luca_verifier.py`, `cli.py`, `cli_render.py`: Add read-only `bank2luca verify [files...]` subcommand (defaulting to `output/*_luca*.xlsx`) validating 14-column (`A:N`) headers, `<= 400` data rows per sheet, exact `Decimal` per-voucher `Borç == Alacak` balance across all sheets, single unique `Evrak No` per voucher, `Fiş Tarihi == Evrak Tarihi`, non-empty `Hesap Kodu` (warning on `999.99.999`), `Belge Türü == "MF"`, unescaped formula prefixes (via `read_xlsx_all_sheets(..., data_only=False)`), and `is_edefter_safe` text checks.

### Fixed
- `pdf_reader.py`: Restrict `_detect_pdf_currency()`'s amount-suffix fallback to header lines before the transaction table so a single FX mention in a page-1 transaction description cannot reclassify a `TRY` PDF statement.
- `virman_index.py`, `pipeline.py`: Track leg `direction` in `IntraCompanyTransferRegistry.check_and_register()` so same-day round-trip `A → B` and `B → A` transfers of identical amount are not falsely suppressed as duplicates.
- `pipeline.py`, `cli.py`: Disambiguate colliding output workbook names across multi-subfolder runs via `reserved_output_paths` so statements sharing a filename stem do not overwrite each other.
- `cli_render.py`: Clamp per-row `det_count` at `0` in `_render_overall_summary()` so `Det.%` can never display a negative percentage.

## [0.6.6] - 2026-12-28

### Fixed
- `tabular.py`, `booked_ledger.py`, `journal_learner.py`: Read all XLSX sheets (`read_xlsx_all_sheets`) in `parse_prior_luca_output_xlsx`, `parse_luca_muavin_xlsx`, and `parse_luca_yevmiye_xlsx` so chunked multi-sheet exports are fully deduplicated and ingested.
- `statement_parser.py`, `pipeline.py`, `cli.py`: Surface dropped statement-row anomalies (`bad_date`, `bad_amount`, `both_debit_credit`) as warnings via `parse_statement_file_with_warnings` while separating benign blank/zero rows.
- `models.py`, `statement_parser.py`, `pdf_reader.py`: Track `StatementRow.currency_explicit` so `apply_bank_currency_fallback` preserves explicit `TRY` rows; detect PDF header/amount currency and warn on unresolved FX symbols instead of hardcoding `"TRY"`.
- `auto_discover.py`: Isolate LibreOffice `.xls` conversion inside a `tempfile.TemporaryDirectory()`, verify `proc.returncode == 0`, handle `OSError`, guard leading-`-` filenames, and move `.xlsx` / archive `.xls` only after conversion succeeds.
- `reversal_pairs.py`: Require matching currency in `is_matching_reversal_pair` and reject empty-counterparty refund pairings unless both rows share an explicit `reference`.
- `journal_learner.py`: Drop `date.today()` fallbacks in `read_edefter_xml_bytes` and `_extract_yevmiye_row_checked` (skipping + warning on unparseable dates); group `parse_luca_yevmiye_xlsx` by `(entry_date, entry_no)`; handle UTF-16 BOM / NUL stripping in `is_yevmiye_xml_member`; cap standalone XML reads at `MAX_ZIP_MEMBER_BYTES`.
- `tabular.py`, `auto_discover.py`, `sanitizer.py`: Support quoted multiline CSV fields via `io.StringIO(..., newline="")` and check the first non-empty line for delimiter fallback; use bounded sample reads (with UTF-8 tail trimming in `detect_csv_encoding`); add `allow_thousands_dot=False` when parsing FX rates so 3-decimal rates (e.g. `34.125`) are preserved.
- `booked_ledger.py`: Restrict `_is_muavin_summary_row` to anchored patterns and exclude the description column so real transactions containing words like `"devir"` or `"toplam:"` are retained.
- `luca_writer.py`, `pipeline.py`: Guard `_build_akpos_lines` to `TRY` only and surface skipped zero-amount line counts via `build_voucher_lines_with_stats`.
- `text_safety.py`: Replace `value != value` with `not math.isfinite(value)` in `normalize_doc_no`.

### Changed
- `workspace.py`, `memory.py`, `chart.py`, `tcmb.py`: Consolidate atomic writes into `atomic_write_text` using `tempfile.NamedTemporaryFile(dir=target.parent, delete=False)` with `except BaseException:` cleanup and re-raise.
- `llm_client.py`: Catch `OSError` in `_start_ollama_serve` and return `False`.
- `safe_xml.py`: Replace Turkish message substring matching in `iter_zip_xml_members` with a dedicated `_ZipLimitError(ValueError)`.
- `cli.py`: Warn with the filename when pass-1 cross-statement indexing skips an unreadable statement.
- `memory.py`: Merge `bank_map` non-destructively (preserving existing keys) in `import_from`.

## [0.6.5] - 2026-12-28

### Security & Hardening
- `tcmb.py`: HTTPS yönlendirme kısıtı ve maksimum yanıt boyutu (2 MiB) sınırı.
- `safe_xml.py`: İç içe ZIP gezginine `max_members` ve kümülatif bayt bütçesi.
- `memory.py`: Hariç tutulan hesapta ikincil açık adaya düşme desteği.
- `auto_discover.py`: Arşiv taşımasında aynı adlı dosya üzerine yazmayı önleyen sayaç.
- `workspace.py`: `init_profile_file()` için atomik `.tmp` → `replace()` yazımı.
- `pdf_reader.py`: Modül seviyesi ön-derlenmiş regex desenleri.

## [0.6.4] - 2026-12-28

### Added
- Add cross-platform headless LibreOffice discovery (`auto_discover.find_libreoffice_binary()`) supporting Linux (`PATH`), Windows 11 (`soffice.com`/`soffice`/`libreoffice` on `PATH` plus `ProgramFiles`/`ProgramFiles(x86)` standard paths), and macOS (`/Applications/LibreOffice.app/Contents/MacOS/soffice`), with OS-neutral fallback messaging and unit tests (#31).
- Add standalone GitHub Pages product showcase page at `docs/index.html` with interactive layer filters, tabbed quickstart snippets, and synthetic sample data (#31).

### Documentation
- Document the 1-1 multiset booked-ledger pre-filter (handling mixed weekly/monthly bank entry frequencies without trimming statements) and 3-step usage tips (source files, preferred Ollama models `gemma4`/`qwen2.5`/`qwen3`/`phi4-mini`/`llama3`, Windows `winget` LibreOffice hint, `--dry-run` workflow) in `README.md` (#31).

## [0.6.3] - 2026-12-28

### Fixed & Hardened
- Lock `[tool.ruff.lint.mccabe] max-complexity = 10` in `pyproject.toml` (#29).
- Add `_reject_self_account()` in `pipeline.py` so no generic rule, TOML rule (regardless of `rule_id`), chart match, or memory entry can return `bank_account_code` as its own counterpart (#29).
- Apply `exclude_substrings` before the singleton check in `bank_account_selectors._pick_bank_scoped_leaf()` and document/test the fallback when all leaves are excluded (#29).
- Align `llm_client.OllamaClient.suggest_account()` so `allowed_codes` and `cache_key` match the same `visible_candidates = leaf_candidates[:15]` slice passed to `_build_suggestion_prompt()`, and add lifecycle tests for `__enter__`/`__exit__`/`close()` (#29).
- Replace all 4 production `assert` statements in `luca_writer.py` with explicit `ValueError` checks (#29).
- Include currency code in `virman_index.resolve_group_sum_matches()` reason notes (e.g., `2.000,00 USD`, `350.000,00 TRY`) (#29).
- Read `rules/local_rules.toml` once via `load_effective_rules_and_virman_tags()` with contextual `ValueError` messages on read/parse errors, and cache compiled rule regexes with `@lru_cache(maxsize=128)` (#29).
- Index `booked_ledger._counter_buckets` by `(direction, entry_date)` and restrict `_iter_group_candidates()` to the `±day_tolerance` window (#29).

### Tests
- Add `tests/test_v063_audit_hardening.py` raising coverage to 90% overall (177 tests passing), notably improving `company_identity.py` (73% → 84%), `booked_ledger.py` (76% → 84%), and `bank_account_selectors.py` (77% → 81%) (#29).

## [0.6.2] - 2026-12-28

### Fixed
- Reject LLM suggestions in `llm_guards.validate_post_llm_decision()` when `bank_account_code` is set and matches `decision.account_code.strip()`, preventing a `102.*` bank account from posting opposite itself; extracted `_is_invalid_target_account()` to keep `C901 <= 10` (#27).
- Add partner current-account prefixes `131`, `331`, and `431` to `chart.COUNTERPART_PREFIXES` for deterministic 0-LLM `CHART` matching (#27).
- Add professional title prefixes `av`, `dr`, `smmm`, and `ymm` to `normalization.COMPANY_STOP_WORDS` so accounts like `Av.Ali Yılmaz` match descriptions without failing the lead-token check (#27).

### Documentation & Maintenance
- Add multi-company isolation (`1 folder = 1 company`) guide and synthetic `rules/local_rules.toml` example to `docs/PORTABILITY.md` and `README.md` (#25).
- Add CI, Release, Python 3.11–3.13, and MIT license badges to `README.md` (#26).
- Bump GitHub Actions `actions/checkout` and `astral-sh/setup-uv` to v7 (#16, #17).

## [0.6.1] - 2026-12-28

### Fixed & Improved
- Keep `booked_ledger` enabled when `--include-booked` is passed so cross-statement `102.*` virman and FAST group-sum matching still work; `--include-booked` now disables only `_partition_booked_rows()` (#23).
- Require the first distinctive account token (exact or >=4-char prefix) in counterpart matching to block trailing sector-word collisions; add `fat tahs` and `fat odeme` to `is_bill_payment` (#23).
- Add shared single-char typo tolerance (`tokens_match_fuzzy`, `fuzzy_token_overlap`: `SequenceMatcher >= 0.80` plus 1-char diff on 4-char tokens) in `sanitizer.is_same_core_entity()` and `llm_guards.violates_cari_name_match()` (#23).
- Never classify `icra dairesi` / `icra mudurlugu` rows as `102` virman; route both `out` and `in` (including `para isteme` / `para aktarimi`) to open `369.*` icra accounts (#23).
- Fallback FX deals on foreign-currency `102.*` accounts to the unique same-bank non-`vadeli` TRY `102.*` account with `review_required=True` (#23).
- Reject `679.*` / `tazminat` / `hasar` LLM suggestions for insurance cancellation refunds lacking `hasar`/`tazminat` and document rule 9 in `DEFAULT_SYSTEM_PROMPT` (#23).
- Prefer open `780.*` before `770.*` for `mektubu` / `mektupid` / `teminat mektubu` / `gayrinakdi` rows, including `in` direction with `review_required=True` (#23).
- Make `pick_pos_108_from_chart()` bank-scoped, match `pos` + `batch`/`satis` inflows to the bank's `108.*`, and route `pos yazilim`/`donanim bakim`/`pos bakim ucret`/`okc hizmet` outflows to open `780.*`/`770.*` ÖKC/POS maintenance accounts (#23).
- Support optional `[virman].tags` whole-word triggers in `rules/local_rules.toml` (public `default_rules.toml` unchanged) (#23).

## [0.6.0] - 2026-12-28

### Added
- Add bank-independent same-day split-transfer (FAST limit) group-sum matching across `booked_ledger.py` (`_counter_entries`, `add_counter_entry`, `find_group_total_counter_account`), `virman_index.py` (`find_group_counter_leg`, `resolve_group_sum_matches`), and 3-pass `pipeline.py` (0 LLM before fallback) (#19).
- Add `pytest-cov>=5.0` to dev dependencies and enable `--cov=bank2luca --cov-report=term-missing` in `CI/lint-and-test` (#19).
- Extract `src/bank2luca/cli_render.py` and `src/bank2luca/statement_parser.py` with full backwards-compatible re-exports (#20).
- Add shared size-capped `iter_zip_xml_members()` helper in `src/bank2luca/safe_xml.py` and update `README.md` module table (#20).

### Changed & Refactored
- Reuse `iter_zip_xml_members()` across `auto_discover.py`, `company_identity.py`, and `journal_learner.py` (#20).
- Remove duplicate noise-stripping pass on `party` in `sanitizer.build_clean_description()` and precompile hot-path regexes in `bank_registry.py` and `bank_account_selectors.py` (#20).
- Reduce McCabe complexity to `C901 <= 10` across all 9 flagged functions (0 violations across `src/`) (#20).
- Update `.github/ISSUE_TEMPLATE/bug_report.yml` placeholder version to `0.6.0`.

## [0.5.0] - 2026-12-28

### Added
- Add MIT `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, PR/issue templates, and `pyproject.toml` license/URL metadata (#13).
- Add zero-dependency `src/bank2luca/safe_xml.py` (`parse_safe_xml`, `read_zip_member_capped`) and `tests/test_security_hardening.py` (#14).
- Add Dependabot config and expand CI test matrix to Python 3.11/3.13 (Ubuntu) and Python 3.12 (Windows) (#15).

### Security & Fixes
- Anonymize realistic-looking test fixtures (including a mod-97-valid IBAN) (#13).
- Reject DTD/ENTITY XML declarations and enforce a 64 MiB streaming cap on ZIP member decompression (#14).
- Validate `https://` scheme in `default_tcmb_fetch()`, pass versioned `User-Agent`, resolve absolute `ollama` binary path, add LibreOffice `timeout=60`, block path traversal in `init_profile_file()`, make `memory.export_to()` atomic, validate `memory.import_from()` counts, and replace production `assert` in `journal_learner.py` (#14).

### Documentation
- Sync `README.md` module table and `docs/PORTABILITY.md` (all 9 builtin profiles, `--no-llm`) (#15).

## [0.4.0] - 2026-12-28

### Changed
- Detect self-company (`102 ↔ 102`) transfers when **both sender and receiver** match the processed company's core tokens, regardless of description keywords (`virman`, `maaş`, `vergi`, `kredi`, etc.) or missing IBANs in mizan `102.*` (#11).
- Remove loose `"virman"` keyword matching from `format_standardized_description()`; label rows `"Virman"` only for `VIRMAN_RULE_IDS` or proven self-company sender+receiver pairs (#11).
- Propagate `own_company_name` from `pipeline.py` to `luca_writer.py` and `format_standardized_description()` (#11).
- Allow proven cross-bank self-company `102.*` transfers in post-LLM guards while blocking bare `"virman"` keyword bypasses on third-party transfers (#11).

### Performance
- Add fast `fold_turkish` pre-check in `extract_sender_and_receiver()` to skip transfer regexes and backtracking on non-transfer rows (#11).
- Reuse computed `is_self_parties` flag across `virman_rules.py` and `llm_guards.py` (#11).
- Precompile hot-path regexes and cache `extract_core_company_tokens()` / `_own_core_phrase()` with `lru_cache(maxsize=512)` (#11).
- Precompute account digit tokens before the width loop in `_pick_102_by_account_suffix()` (#11).

## [0.3.0] - 2026-12-28

### Added
- Do not let noisy `counterparty` fields block proven `102` virman matches (#9).
- Refine concise Luca description cleaning and preserve FX rates (#8).
- Add e-Defter/SQL text safety, noise removal, FX truncation, and standardized Luca descriptions (#6).
- Precompute chart leaf index, compile bank regexes, and reuse chart/Ollama client (#5).

## [0.2.0] - 2026-12-27

### Added
- Two-pass virman matching, booked ledger pre-filter, 70-bank TCMB registry, and architecture refactor (#3).
- Ollama preflight check and local auto-start (#2).
- 6 builtin Turkish bank profiles with auto-detection and B/A direction mapping (#1).
