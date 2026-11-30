# CLAUDE.md

## Code style rules

- **No comments.** Do not write comments in code or config files (`#`, `//`, `--`, etc.).
  Code must explain itself through names and structure. The only allowed exceptions are
  tool directives such as `# noqa: <code>` and `# ty: ignore[<rule>]`, written bare
  without any explanation after them, and the `#!` shebang line in scripts.
- **Docstrings in English.** Every docstring (module, class, function) must be written in English.
  User-facing strings (API messages, notifications, seed data) may stay in Ukrainian.

## Checks

```bash
uv run ruff check . && uv run ruff format --check . && uv run ty check && uv run pytest
```
