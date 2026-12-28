# Contributing to bank2luca

Thank you for contributing!

## Local Setup

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest -v
```

## Pull Request Workflow

1. Create a feature or fix branch from `main` (never push directly to `main`).
2. Keep test fixtures **100% synthetic** — never include real company names, IBANs (that pass mod-97 for real accounts), VKN/TCKNs, card prefixes, invoice numbers, or bank statements.
3. Ensure `ruff check .`, `ruff format --check .`, and `pytest` pass locally.
4. Open a pull request against `main` and wait for the `lint-and-test` CI check to pass.
