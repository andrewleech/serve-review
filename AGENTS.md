# AGENTS.md

serve-review is a git pre-push hook. It pauses `git push`, serves the diff in a web UI, and blocks until the developer approves or denies. A denial returns structured JSON feedback to the agent. Python package in `src/serve_review/`, tests in `tests/`.

## Setup

The repo has a `.pre-commit-config.yaml` (ruff and ruff-format). It is not active until installed in each clone, so run once after cloning:

```bash
uv run pre-commit install
```

## Before pushing

Run the checks that CI runs, and fix any failure first:

```bash
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run mypy src/
uv run pytest -v
```

## Pushing

The pre-push hook blocks until the developer approves the review in the web UI. When you push with the agent shell tool, set the command timeout to unlimited (`timeout: 0`) so the push is not killed while it waits. Do not background the push; the review URL is printed to stderr.
