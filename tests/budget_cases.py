"""Shared boundary cases for a two-cent reservation, with no prior spend."""

# Task limit, daily limit, expected provider calls.
BUDGET_CASES = ((2, 2, 1), (1, 2, 0), (2, 1, 0))
