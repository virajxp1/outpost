.PHONY: check

check:
	ruby scripts/check.rb
	@if command -v actionlint >/dev/null; then actionlint; else echo "actionlint not installed; CI runs it (brew install actionlint)"; fi
