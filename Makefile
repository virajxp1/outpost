.PHONY: check

check:
	uv sync --locked --extra core
	uv run --no-sync ruff format --check src tests
	uv run --no-sync ruff check src tests
	uv run --no-sync basedpyright
	uv run --no-sync python scripts/check_tests.py
	uv build
	ruby scripts/check.rb
	ruby scripts/test_check_spec.rb
	ruby scripts/check_spec.rb
	ruby scripts/check_workflows.rb
	ruby scripts/test_check_workflows.rb
	@if [ "$$CI" = true ] || command -v actionlint >/dev/null; then \
		actionlint; \
	else \
		echo "actionlint not installed; CI runs it (brew install actionlint)"; \
	fi
	@echo "Repository checks passed"
