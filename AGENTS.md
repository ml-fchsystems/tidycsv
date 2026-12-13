# Agent Operating Rules

- Lint: uv run ruff check .
- Type check: uv run mypy --strict src tests
- Test: uv run pytest
- Abort with exit code 2 if .workspace-paused exists or ACTIVE_MODE is false.
