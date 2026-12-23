"""Shared bounded vocabulary for network names, slugs, sessions and pins."""

import re
from hmac import compare_digest

GCP_NAME_ID = r"[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?"
GCP_NAME = re.compile(GCP_NAME_ID)
INSTALLATION_ID = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
INSTALLATION = re.compile(INSTALLATION_ID)
GCP_PROJECT_ID = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
GCP_PROJECT = re.compile(GCP_PROJECT_ID)
GCP_REGION_ID = r"[a-z]+-[a-z]+[0-9]+"
GCP_REGION = re.compile(GCP_REGION_ID)
GCP_ZONE_ID = r"[a-z]+-[a-z]+[0-9]+-[a-z]"
GCP_ZONE = re.compile(GCP_ZONE_ID)
SHA1 = "[0-9a-f]{40}"
SHA1_PATTERN = f"^{SHA1}$"
SHA1_ID = re.compile(SHA1_PATTERN)
TASK_NUMBER_PATTERN = POSITIVE_INT_PATTERN = r"[1-9][0-9]*"
TASK_REF_PATTERN = rf"^refs/heads/outpost/{TASK_NUMBER_PATTERN}$"
TASK_REF = re.compile(TASK_REF_PATTERN)
SLUG_SEGMENT_PATTERN = r"[A-Za-z0-9_.-]+"
SLUG_SEGMENT = re.compile(f"^{SLUG_SEGMENT_PATTERN}$")
PATH_SEGMENT_PATTERN = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
SLUG_PATTERN = f"{SLUG_SEGMENT_PATTERN}/{SLUG_SEGMENT_PATTERN}"
SLUG_ANCHORED = f"^{SLUG_PATTERN}$"
SLUG = re.compile(SLUG_ANCHORED)
SESSION_PATTERN = r"[0-9a-f]{32}"
SESSION_ANCHORED = f"^{SESSION_PATTERN}$"
SESSION_ID = re.compile(SESSION_ANCHORED)
HEX64 = "[0-9a-f]{64}"
PIN_ANCHORED = f"^{HEX64}$"
PIN_PATTERN = re.compile(PIN_ANCHORED)


def pin_text(value: object) -> str | None:
    if type(value) is not str or not PIN_PATTERN.fullmatch(value):
        return None
    return value


def slug_text(value: object, *, segments: int | None = 2) -> str | None:
    if type(value) is not str or not value:
        return None
    parts = value.split("/")
    if segments is not None and len(parts) != segments:
        return None
    if any(part in {".", ".."} or not SLUG_SEGMENT.fullmatch(part) for part in parts):
        return None
    return value


def pins_match(left: object, right: object) -> bool:
    """Compare two canonical SHA-256 certificate pins in constant time."""
    first = pin_text(left)
    second = pin_text(right)
    return first is not None and second is not None and compare_digest(first, second)
