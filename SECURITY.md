# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.4.x` / `0.5.x` | Yes |
| `< 0.4.0` | No |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities or real financial/PII data leaks.

Instead, report privately via [GitHub Security Advisories](https://github.com/taragay-mk/bank2luca/security/advisories/new) with:
- A clear description of the issue and potential impact
- Minimal **synthetic** reproduction steps (never attach real bank statements, IBANs, VKNs, or e-Defter files)

You can expect an initial response within 5 business days.

## Handling Financial Data

- `bank2luca` runs locally and ignores statement/ledger files in `.gitignore`.
- Never commit `.xlsx`, `.xls`, `.csv`, `.xml`, `.pdf`, `memory.json`, `accounts_cache.json`, or `data/` files to any repository or pull request.

## Local Data Retention & Erasure (KVKK / GDPR)

- Workspace state files (`data/memory.json`, `data/accounts_cache.json`, and exported memory JSON) are written with `0600` owner-only permissions on POSIX systems.
- To remove learned descriptions or bank mappings matching a counterparty, IBAN, or keyword from local memory, run `uv run bank2luca forget <pattern>` (preview first with `--dry-run`).
- For full local erasure of cached state, delete the workspace `data/` directory.
- Remote LLM endpoints require `https://` and explicit `--allow-remote-llm` opt-in; email addresses, Turkish mobile numbers, IBANs, and labeled `TCKN`/`VKN` tokens are masked before prompts are sent.
