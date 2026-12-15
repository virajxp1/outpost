.PHONY: check

check:
	uv sync --locked
	uv run --no-sync ruff format --check src tests
	uv run --no-sync ruff check src tests
	uv run --no-sync basedpyright
	uv run --no-sync pytest -q src tests
	uv build
	ruby scripts/check.rb
	@if command -v actionlint >/dev/null; then actionlint; else echo "actionlint not installed; CI runs it (brew install actionlint)"; fi
