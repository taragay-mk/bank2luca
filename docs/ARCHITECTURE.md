# `bank2luca` — Technical Architecture Briefing (`v0.6.14`)

> Snapshot generated from commit `b1e5359` (`v0.6.14`, 2026-12-29).

## 1. Executive Summary

`bank2luca` is a local-first, single-process Python 3.11+ CLI application that converts heterogeneous Turkish bank statements (`.csv`, `.xlsx`, `.xls`, digital `.pdf`) into balanced **Luca MMP 14-column (`A:N`) `MF` mahsup fişi** Excel workbooks plus an auditable review report.

| Dimension | Fact / Metric |
| --- | --- |
| **Runtime dependencies** | 4 only: `openpyxl>=3.1`, `httpx>=0.27`, `rich>=13.7`, `pdfplumber>=0.11` (**zero `pandas`**) |
| **Production code** | **32 `.py` modules** · **13,971 raw lines** (**12,428 SLOC**) in [`src/bank2luca/`](../src/bank2luca/) |
| **Embedded assets** | **11 TOML files** · **720 lines** (9 bank profiles, `default_rules.toml`, 70-bank TCMB 2026 registry) |
| **Test suite** | **34 `.py` files** (**32 `test_*.py`** + 2 golden helpers) · **10,554 lines** + **5 golden JSON snapshots** (478 lines) · **230 tests / 91% line coverage** |
| **Docs & config** | 1,956 lines excl. architecture docs (`docs/index.html`: 1,235; `CHANGELOG.md`: 241; `README.md`: 169; `PORTABILITY.md`: 119; config/CI & policy: 192) |
| **Dependency graph** | Strict DAG (**0 circular imports**); McCabe complexity hard-locked at **`C901 <= 10`** in [`pyproject.toml`](../pyproject.toml) |
| **Arithmetic model** | Exact `Decimal` (`TWO_DP = 0.01`, `ROUND_HALF_UP`); zero floating-point money calculations |
| **State & tenancy** | Directory-scoped isolation (`1 folder = 1 company`); JSON state (`data/memory.json`, `data/accounts_cache.json`), POSIX `0600`; SHA-256 skips unchanged input files only (overlapping statements rely on ledger & prior-output matching, and `--force` disables prior-output filtering for all statements in that run) |
| **CI matrix** | Ubuntu (Python 3.11, 3.12 w/ coverage, 3.13) + Windows 11 (Python 3.12) in [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) |

---

## 2. End-to-End Execution Flow

```mermaid
flowchart TD
    A["Workspace (PWD = 1 company)"] --> B["auto_discover.py<br/>Find statements, mizan, e-Defter, yevmiye, muavin<br/>Isolated LibreOffice .xls to .xlsx"]
    B --> C["company_identity.py<br/>Detect active company; guard foreign statements"]
    C --> D["Pass 0: Shared Per-Run Caches<br/>sha_cache, journal_cache, muavin_cache,<br/>effective_rules_bundle, Ollama preflight"]
    D --> E["booked_ledger.py and journal_learner.py<br/>e-Defter > Yevmiye XLSX > 102 Muavin<br/>+ prior Luca outputs (multi-sheet)"]
    E --> F["Pass 1: virman_index.py<br/>CrossStatementIndex across all statements and ledger"]
    F --> G["Pass 2: pipeline.py<br/>Parse CSV/XLSX/PDF + Bakiye continuity check<br/>1. Booked 1-1 multiset filter (deduped + disambiguated)<br/>2. Reversal pairs (±1 day)<br/>3. Rules, Memory, Chart"]
    G --> H["Pass 3: Group-Sum Split Transfer Resolution<br/>(FAST limit N-to-1 same-day matching)<br/>before LLM fallback"]
    H --> H2["Optional Local LLM + Guards<br/>(TCMB + Ollama + llm_guards.py + 999.99.999 fallback)"]
    H2 --> I["luca_writer.py<br/>14-col MF vouchers (<=400 rows/sheet, intact AKPOS)<br/>+ Inceleme_Raporu.xlsx"]
    I --> J["luca_verifier.py (bank2luca verify)<br/>Read-only structural, Decimal balance and text-safety audit"]
```

### Architectural Style

- **Functional core with immutable value objects**: Domain models in [`models.py`](../src/bank2luca/models.py) are `@dataclass(frozen=True)`. Most modules are stateless function collections (`C=0`), reserving classes only for genuine stateful registries and clients (`MemoryStore`, `BookedLedgerIndex`, `CrossStatementIndex`, `IntraCompanyTransferRegistry`, `OllamaClient`, `ChartOfAccounts`, etc.).
- **Shared per-run caches**: `_cmd_auto` in [`cli.py`](../src/bank2luca/cli.py) passes `sha_cache`, `journal_cache`, `muavin_cache`, and preloaded `effective_rules_bundle` across stages so large XML/ZIP/XLSX artifacts are hashed and parsed once.
- **No silent data loss**: Dropped statement rows (`bad_date`, `bad_amount`, `both_debit_credit`), running-balance discontinuities, FX spreads (`646`/`656`), and TCMB lookback exhaustion all surface explicitly as warnings.

---

## 3. Complete Module Inventory & Lines of Code

*Legend: `Raw` = total lines; `SLOC` = non-blank, non-comment lines; `C / F` = top-level classes / functions; `Fan-in` = count of internal modules importing this module.*

### Layer 0 — Foundation & Zero-Internal-Dependency Leaf Modules

| Module | Raw | SLOC | C / F | Fan-in | Responsibility |
| --- | ---: | ---: | ---: | ---: | --- |
| [`models.py`](../src/bank2luca/models.py) | 246 | 209 | 9 / 1 | 22 | Frozen dataclasses (`StatementRow`, `AccountInfo`, `Rule`, `MatchDecision`, `VoucherLine`, `JournalEntry`, `ProfileConfig`, `IngestedFileRecord`, `PipelineResult`), `UNMATCHED_FALLBACK_CODE`, `FX_TL_TOLERANCE`, `VIRMAN_DAY_TOLERANCE`, `BANK_FEE_RULE_IDS`, `VIRMAN_RULE_IDS`. |
| [`text_safety.py`](../src/bank2luca/text_safety.py) | 271 | 211 | 0 / 18 | 5 | SQL/e-Defter safe text sanitization, `cp1254` compliance checks (`is_edefter_safe`), FX-rate-preserving truncation, `normalize_doc_no` (using `math.isfinite`). |
| [`safe_xml.py`](../src/bank2luca/safe_xml.py) | 153 | 138 | 1 / 5 | 4 | XXE/DTD/ENTITY-blocking XML parser, streaming 64 MiB ZIP member cap, recursive `iter_zip_xml_members()` with `max_members` + cumulative byte budget, dedicated `_ZipLimitError`. |
| [`assets.py`](../src/bank2luca/assets.py) | 59 | 44 | 0 / 6 | 4 | Package-safe TOML loader using `importlib.resources.files("bank2luca")` (wheel/editable/zip-import safe). |
| [`__init__.py`](../src/bank2luca/__init__.py) | 5 | 3 | 0 / 0 | — | Package metadata / version export. |

### Layer 1 — Normalization, Registry, Tabular I/O & Workspace

| Module | Raw | SLOC | C / F | Fan-in | Responsibility |
| --- | ---: | ---: | ---: | ---: | --- |
| [`tabular.py`](../src/bank2luca/tabular.py) | 415 | 358 | 0 / 22 | 20 | `quantize_money()` (`Decimal` `ROUND_HALF_UP`), Turkish `Decimal` parser (`allow_thousands_dot=False` for FX rates), date parsing, `safe_cell()` formula-injection guard, CSV decoding (`utf-8-sig` → `cp1254` retry + `\r\n`/`\r`→`\n` normalization + mojibake repair + quoted multiline fields), single/multi-sheet `openpyxl` reader. |
| [`normalization.py`](../src/bank2luca/normalization.py) | 387 | 345 | 0 / 13 | 10 | Turkish folding, legal/professional stop words (`av`, `dr`, `smmm`, `ymm`), cached `extract_core_company_tokens()`, IBAN/suffix extraction, fuzzy typo tolerance (`tokens_match_fuzzy`), email/TR-GSM masking. |
| [`bank_registry.py`](../src/bank2luca/bank_registry.py) | 193 | 156 | 1 / 13 | 7 | Loads 70-bank TCMB 2026 registry ([`tcmb_banks.toml`](../src/bank2luca/assets/tcmb_banks.toml), 422 lines); bank-code/IBAN/alias lookup and name stripping with precompiled regexes. |
| [`sanitizer.py`](../src/bank2luca/sanitizer.py) | 562 | 494 | 0 / 24 | 11 | Noise stripping, sender/receiver extraction (fast Turkish-folded pre-check before regexes), FX detail extraction, `is_same_core_entity()`, concise Luca standardized descriptions. |
| [`workspace.py`](../src/bank2luca/workspace.py) | 179 | 156 | 1 / 4 | 5 | Workspace directory layout, centralized `atomic_write_text()` (`NamedTemporaryFile` in target dir, POSIX `0o600`, `except BaseException:` cleanup, `replace()`), traversal-guarded `init_profile_file()`. |

### Layer 2 — Ingestion, Discovery, Identity & Chart/Memory State

| Module | Raw | SLOC | C / F | Fan-in | Responsibility |
| --- | ---: | ---: | ---: | ---: | --- |
| [`pdf_reader.py`](../src/bank2luca/pdf_reader.py) | 764 | 674 | 3 / 30 | 6 | Coordinate-based `pdfplumber` digital PDF parser, short-circuit digital-text check, header currency detection preserving explicit `TRY` anchors, running-balance validation gate, precompiled module-level regexes. |
| [`statement_parser.py`](../src/bank2luca/statement_parser.py) | 352 | 313 | 0 / 15 | 1 | Unified CSV/XLSX/PDF statement parsing, `split_columns` & `signed_amount` B/A direction mapping, `currency_explicit` preservation, `parse_statement_file_with_warnings()`, `check_running_balance_continuity()` (chronological & reverse-chronological). |
| [`auto_discover.py`](../src/bank2luca/auto_discover.py) | 479 | 408 | 1 / 25 | 3 | Recursive workspace file classification, profile auto-detection, cross-platform LibreOffice discovery (`PATH`, Windows `ProgramFiles`/`soffice.com`, macOS bundle), isolated `TemporaryDirectory()` `.xls`→`.xlsx` conversion with exit-code/timeout checks and collision-safe archiving. |
| [`company_identity.py`](../src/bank2luca/company_identity.py) | 180 | 151 | 1 / 9 | 1 | Infers active company identity from e-Defter/Yevmiye/Mizan (or statement majority) and flags/skips foreign-company statements accidentally placed in the same folder. |
| [`chart.py`](../src/bank2luca/chart.py) | 863 | 772 | 1 / 22 | 9 | Luca Mizan loader, closed-account filtering, leaf-account enforcement, currency compatibility, precomputed leaf index, `102.*` and counterpart (`120/320/131/331/431/159/...`) matching with lead-token verification. |
| [`memory.py`](../src/bank2luca/memory.py) | 366 | 337 | 1 / 1 | 6 | `MemoryStore`: JSON counterparty memory, `_token_cache` (`frozenset[str]`) for fuzzy lookup, non-destructive `bank_map` merging on `import`, SHA-256 `ingested_files`, secondary-candidate fallback on excluded accounts, KVKK/GDPR `forget()`. |
| [`journal_learner.py`](../src/bank2luca/journal_learner.py) | 457 | 407 | 0 / 17 | 4 | In-memory GİB e-Defter XML/ZIP parsing (UTF-16 BOM / NUL handling, size-capped standalone XML) and multi-sheet Luca Yevmiye XLSX parsing grouped by `(entry_date, entry_no)`; drops `date.today()` fallbacks. |
| [`booked_ledger.py`](../src/bank2luca/booked_ledger.py) | 1,067 | 978 | 2 / 21 | 3 | Multi-sheet `BookedLedgerIndex` prioritizing `e-Defter > Yevmiye XLSX > 102 Muavin` plus token-aware deduplicated prior Luca outputs (scoped voucher keys `(account, date, direction, amount, no)`, shared distinctive tokens, or both-empty fallback). Flags any unpaired auth/prior overlap and same-amount ties (`review_required=True`). |

### Layer 3 — Accounting Intelligence, Virman Matching & Rules

| Module | Raw | SLOC | C / F | Fan-in | Responsibility |
| --- | ---: | ---: | ---: | ---: | --- |
| [`accounting_rules.py`](../src/bank2luca/accounting_rules.py) | 881 | 783 | 0 / 24 | 1 | Deterministic domain rules: time deposits/stopaj, loans, credit cards, `icra` (`369.*`), guarantee letters (`780.*` preferred over `770.*`), POS/ÖKC maintenance, `AKPOS` `KS:` commissions, bill payments, tax/SGK, payroll, fees. |
| [`bank_account_selectors.py`](../src/bank2luca/bank_account_selectors.py) | 467 | 403 | 0 / 20 | 1 | Chart-driven bank-scoped leaf account selectors (`exclude_substrings` applied before singleton check) for fees, POS (`108.*`), withholding tax, interest, payroll. |
| [`virman_rules.py`](../src/bank2luca/virman_rules.py) | 554 | 488 | 0 / 19 | 1 | Proven self-company `102 ↔ 102` detection (sender+receiver core match, IBAN, suffix, TCMB bank code, local `[virman].tags`) and FX buy/sell matching with unique same-bank non-`vadeli` TRY fallback (`review_required=True`). |
| [`virman_index.py`](../src/bank2luca/virman_index.py) | 445 | 406 | 3 / 7 | 1 | Bucketed `CrossStatementIndex` (`(direction, txn_date)`) and `IntraCompanyTransferRegistry` (`(min_bank, max_bank, txn_date)`). Handles symmetric `TRY ↔ EUR/USD` matching via `tl_amount`, directional duplicate suppression (allowing same-day round-trips `A→B` and `B→A`), `find_fx_spread_match()` (`0.05 < |ΔTL| <= 3%` flagged for `646`/`656` review), and `resolve_group_sum_matches()`. |
| [`reversal_pairs.py`](../src/bank2luca/reversal_pairs.py) | 153 | 139 | 0 / 4 | 2 | `±1 day` matching-amount/currency reversal & refund pairing (runs after booked filtering); blocks empty-counterparty pairing unless both legs share an explicit `reference`. |
| [`rules_engine.py`](../src/bank2luca/rules_engine.py) | 352 | 307 | 1 / 15 | 4 | Merges embedded [`default_rules.toml`](../src/bank2luca/assets/rules/default_rules.toml) (112 lines) with optional workspace `rules/local_rules.toml` in a single read (`load_effective_rules_and_virman_tags()`); `@lru_cache(maxsize=128)` compiled regexes. |

### Layer 4 — External Integrations & LLM Guardrails

| Module | Raw | SLOC | C / F | Fan-in | Responsibility |
| --- | ---: | ---: | ---: | ---: | --- |
| [`tcmb.py`](../src/bank2luca/tcmb.py) | 256 | 225 | 3 / 3 | 2 | Stdlib TCMB daily XML FX client with HTTPS redirect enforcement, 2 MiB response cap, disk JSON cache (warns on corrupt cache; rejects empty XML bulletins), **15-day** holiday-bridge lookback with exhaustion warning, circuit breaker, `--no-tcmb` offline bypass. |
| [`llm_client.py`](../src/bank2luca/llm_client.py) | 543 | 476 | 3 / 14 | 2 | Optional Ollama `/api/tags` auto-discovery (`gemma4`, `qwen2.5`, `qwen3`, `phi4-mini`, `llama3`), `think: false`, local `ollama serve` auto-start (`OSError`-safe), loopback-only `http://` (`https://` + `--allow-remote-llm` for remote), strict prompt masking (never sends raw `row.description`), aligned `visible_candidates = leaf_candidates[:15]` for cache/allowed-codes, token telemetry, circuit breaker. |
| [`llm_guards.py`](../src/bank2luca/llm_guards.py) | 249 | 231 | 0 / 7 | 1 | Post-LLM deterministic firewall: rejects self-accounts, parent/closed accounts, cross-bank/currency mismatches, loose `"virman"` keyword bypasses, `679.*`/damage codes on insurance-cancellation refunds, and cari mismatches (with fuzzy lead-token check). |

### Layer 5 — Orchestration, Output, Verification & Presentation

| Module | Raw | SLOC | C / F | Fan-in | Responsibility |
| --- | ---: | ---: | ---: | ---: | --- |
| [`pipeline.py`](../src/bank2luca/pipeline.py) | 1,062 | 992 | 0 / 23 | 1 | Core statement processor: coordinates parsing, balance continuity, booked filtering, reversal pairs, decision cascade, `_reject_self_account()`, TCMB/LLM fallback, quality alarms, `reserved_output_paths` collision disambiguation, and stats aggregation. |
| [`luca_writer.py`](../src/bank2luca/luca_writer.py) | 553 | 503 | 0 / 15 | 3 | Emits Luca MMP 14-column (`A:N`) `MF` vouchers with deterministic `BNK-YYYYMMDD-<6-hex>` IDs (`<=400` data rows/sheet, never splits multi-line `TRY`-only `AKPOS` vouchers), explicit `ValueError` invariants (zero prod `assert`s), exact `Decimal` balance check, zero-amount skipped-line stats, and color-coded `Inceleme_Raporu.xlsx` (re-exports `quantize_money`). |
| [`luca_verifier.py`](../src/bank2luca/luca_verifier.py) | 191 | 167 | 1 / 7 | 1 | Read-only auditor (`bank2luca verify`): checks headers, `<=400` rows/sheet, per-voucher `Borç == Alacak` across all sheets, unique `Evrak No`, `Fiş Tarihi == Evrak Tarihi`, non-empty `Hesap Kodu` (warns on `999.99.999`), `MF`, unescaped formula prefixes (`data_only=False`), and `is_edefter_safe`. |
| [`cli_render.py`](../src/bank2luca/cli_render.py) | 253 | 223 | 0 / 11 | 1 | `rich` tables, discovery summary, layer distribution, clamped `Det.%`, quality alarms, and interactive `102.*` account binding prompts. |
| [`cli.py`](../src/bank2luca/cli.py) | 1,014 | 931 | 0 / 28 | 0 | Argument parser and dispatcher for parameterless PWD auto-mode plus 7 subcommands (`run`, `learn`, `profile-init`, `export`, `import`, `forget`, `verify`). |

> **Total `src/bank2luca/*.py`**: **32 files · 13,971 raw lines · 12,428 SLOC**

### Assets & Test Suite Breakdown

- **Embedded TOML assets (`src/bank2luca/assets/`, 720 lines)**:
  - `tcmb_banks.toml` — 422 lines (70 banks)
  - `rules/default_rules.toml` — 112 lines (role-based portable defaults, zero hardcoded client sub-accounts)
  - 9 bank profiles — 186 lines combined (`standard`, `signed_amount`, `pdf_digital`, `akbank_csv`, `akpos_csv`, `garanti_xlsx`, `isbank_xlsx`, `qnb_xlsx`, `vakifbank_xlsx`)
- **Tests (`tests/`, 34 `.py` files / 10,554 lines + 478 JSON lines)**:
  - **32 `test_*.py` modules** (31 unit/integration/regression modules + `test_golden_e2e.py`; largest: `test_virman_and_cross_index.py` at 707 lines, `test_v0611_booked_and_reversal_safety.py` at 555 lines, `test_llm_guards_and_counterpart.py` at 506 lines, `test_pdf_reader.py` at 493 lines)
  - 2 golden helper modules (`tests/golden/__init__.py`, [`tests/golden/builders.py`](../tests/golden/builders.py), 244 lines) + 5 JSON snapshots (478 lines) — **zero binary fixtures** — covering `TRY XLSX`, `EUR XLSX` (seeded TCMB cache), `CP1254` multiline `CRLF CSV`, multi-page `PDF`, and `420`-row multi-sheet `AKPOS`.

---

## 4. Decision Pipeline & Safety Invariants

Every transaction traverses a strict **deterministic-first** cascade (LLM is strictly a guarded last resort):

1. **Pre-filter (`booked` → `reversal_pair`)**: Booked 1-1 multiset elimination runs **first** against `e-Defter > Yevmiye > 102 Muavin` plus deduplicated prior Luca outputs (keeping `booked_ledger` live as a cross-statement virman index even under `--include-booked`), with token-based disambiguation for same-amount ties. Unbooked rows then undergo `±1 day` currency-aware reversal pairing.
2. **Deterministic Rules (`rule`)**: Proven self-company `102 ↔ 102` virman (including symmetric `TRY ↔ FX`, directional round-trips, and `646`/`656` spread flagging), POS/AKPOS, `icra` (`369.*`), guarantee letters (`780.*`/`770.*`), loans, time deposits, taxes/SGK, payroll, fees, and `rules/local_rules.toml` overrides / `[virman].tags`.
3. **Memory & Chart (`memory`)**: Workspace `MemoryStore` (token-cached fuzzy match, SHA-256 provenance) + active leaf-only chart matching (`120/320/131/331/431/159/...`) with lead-token validation.
4. **Group-Sum Split Transfer Pass (Pass 3)**: Matches same-day `N`-to-`1` FAST-limit split transfers across bank statements and booked ledger before falling back.
5. **Guarded Optional LLM (`llm`)**: Masked prompt → Ollama (circuit breaker) → `llm_guards.py` hard rejection rules → `_reject_self_account()`.
6. **Safe Fallback (`unmatched`)**: `999.99.999` with `review_required=True` (yellow row in `Inceleme_Raporu.xlsx`); never breaks `Borç == Alacak`.

---

## 5. Top Fan-In & Dependency Health

- **Most imported modules**: `models` (22), `tabular` (20), `sanitizer` (11), `normalization` (10), `chart` (9), `bank_registry` (7), `memory` (6), `pdf_reader` (6), `text_safety` (5), `workspace` (5), `assets` (4), `journal_learner` (4), `rules_engine` (4), `safe_xml` (4).
- **Circular imports**: **0** across all 32 modules.

---

## 6. Architect's Assessment: Strengths & Trade-Offs

### Strengths

- **Acyclic, readable modularity**: 0 circular imports across 32 modules; highest fan-in sits cleanly on stable leaves (`models`, `tabular`, `sanitizer`).
- **Hard-enforced maintainability**: `ruff` `C901 <= 10` prevents monolithic control-flow accretion.
- **Enterprise-grade defensive posture for a CLI**: XXE-free/budgeted ZIP reading, formula-injection escaping, atomic `0600` writes, isolated `.xls` conversion, HTTPS-only remote LLM with explicit consent & PII masking, and a separate read-only `verify` auditor.
- **Zero-binary reproducible testing**: Golden E2E tests generate synthetic `.xlsx`, `.csv`, and `.pdf` inputs in pure Python and run `auto` → `verify` completely offline.

### Trade-Offs / Watch Areas

- **Hotspot module size**: `booked_ledger.py` (1,067 lines), `pipeline.py` (1,062 lines), `cli.py` (1,014 lines), `accounting_rules.py` (881 lines), and `chart.py` (863 lines) stay readable under `C901 <= 10`, though `pipeline.py` (15 internal deps) and `cli.py` (17 internal deps) naturally concentrate orchestration coupling.
- **No external DB / single-user concurrency**: JSON files (`memory.json`, `accounts_cache.json`) are atomic per write and ideal for local `1 folder = 1 company` SMMM workflows, but are not designed for concurrent multi-writer server execution.

> [!WARNING]
> **Known Limits**
>
> 1. **Yellow `booked` rows are not posted:** A flagged `booked` row is excluded from the generated `*_luca*.xlsx` voucher file; the reviewer must cross-check it against the bank statement and post any genuine missing payment manually in Luca.
> 2. **Real Luca round trip pending:** Post-import matching has been verified against simulated ledger exports and has not yet been confirmed with a live Luca MMP import/export round trip.
> 3. **`--force` overlap risk:** Running with `--force` disables prior-output filtering across all statements in that run, which can double-post overlapping statements.
> 4. **POSIX `0600` scope:** Restrictive `0600` permissions apply to atomically written JSON state files (`data/memory.json`, `data/accounts_cache.json`), not to generated Excel outputs (`*_luca*.xlsx`, `Inceleme_Raporu.xlsx`), which also contain counterparty details.
