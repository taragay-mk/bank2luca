# Changelog

All notable changes to `bank2luca` are documented in this file.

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
