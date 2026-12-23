"""Shared bounded vocabulary for network, identity, slug and session checks."""

import re
from hmac import compare_digest
from ipaddress import IPv4Network

RFC1918_NETWORKS = (
    IPv4Network("10.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network("192.168.0.0/16"),
)
PRIVATE_NETWORKS = (IPv4Network("127.0.0.0/8"), *RFC1918_NETWORKS)
SLUG_PATTERN = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
SLUG_ANCHORED = f"^{SLUG_PATTERN}$"
SLUG = re.compile(SLUG_ANCHORED)
SESSION_PATTERN = r"[0-9a-f]{32}"
SESSION_ID = re.compile(f"^{SESSION_PATTERN}$")
PIN_PATTERN = re.compile(r"[0-9a-f]{64}")


def pins_match(left: object, right: object) -> bool:
    """Compare two canonical SHA-256 certificate pins in constant time."""
    if type(left) is not str or type(right) is not str:
        return False
    if not PIN_PATTERN.fullmatch(left) or not PIN_PATTERN.fullmatch(right):
        return False
    return compare_digest(left, right)
