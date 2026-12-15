.PHONY: check

check:
	ruby scripts/check.rb
	ruby scripts/test_check_spec.rb
	ruby scripts/check_spec.rb
	@if [ "$$CI" = true ] || command -v actionlint >/dev/null; then \
		actionlint; \
	else \
		echo "actionlint not installed; CI runs it (brew install actionlint)"; \
	fi
	@echo "Repository checks passed"
