import re
import unicodedata

_TOKEN = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[a-z]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})\b"
)


def redact(text: str) -> str:
    return _TOKEN.sub("<redacted>", text)


_CSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_EMBEDDED = re.compile(_TOKEN.pattern.replace(r"\b", ""))


def clean(value: str, token: str | None = None) -> str:
    """Recognize tokens even when terminal styling obscures word boundaries."""
    if token:
        value = value.replace(token, "<redacted>")
    plain = "".join(
        c
        for c in _CSI.sub("", redact(value)).replace("\t", r"\t")
        if c == "\n" or not unicodedata.category(c).startswith("C")
    )
    if token:
        plain = plain.replace(token, "<redacted>")
    return _EMBEDDED.sub("<redacted>", plain)
