"""Two immutable worker reports per task, separate from authoritative events."""

import json
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from outpost.features.files import Files
from outpost.kernel.chat import unique_fields
from outpost.kernel.redaction import redact

MAX_ROWS = 2048
MAX_BODY = 16384
_CSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")


class Report(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    truncated: bool


class Edit(Report):
    kind: Literal["edit"]
    path: str = Field(min_length=1, max_length=256)
    added: int = Field(ge=0, le=65536)
    removed: int = Field(ge=0, le=65536)
    diff: str = Field(min_length=1, max_length=4096)


class TestResult(Report):
    kind: Literal["test"]
    command: Literal["sh test.sh"]
    passed: bool
    output: str = Field(max_length=2048)


_ENTRY = TypeAdapter(Edit | TestResult)


def clean(value: str, token: str) -> str:
    plain = "".join(
        c
        for c in _CSI.sub("", value)
        if c == "\n" or not unicodedata.category(c).startswith("C")
    )
    return redact(plain.replace(token, "<redacted>"))


def parse(data: bytes, token: str) -> Edit | TestResult:
    report = _ENTRY.validate_python(
        json.loads(data.decode(), object_pairs_hook=unique_fields)
    )
    if isinstance(report, Edit):
        path = clean(report.path, token)
        if not path.strip() or "\n" in path:
            raise ValueError
        report.path = path
        report.diff = clean(report.diff, token)
    else:
        report.output = clean(report.output, token)
    return _ENTRY.validate_python(report.model_dump())


def append(
    files: Files, number: int, worker: tuple[str, str], entry: Edit | TestResult
) -> None:
    data = entry.model_dump_json().encode()
    with files.engine.activity_access(number, worker) as db:
        sql = db.connection().exec_driver_sql
        old = sql(
            "SELECT data FROM activity WHERE number=? AND kind=?", (number, entry.kind)
        ).scalar_one_or_none()
        if old == data:
            return
        if (
            old is not None
            or len(data) > MAX_BODY
            or sql("SELECT count(*) FROM activity").scalar_one() >= MAX_ROWS
        ):
            sql(
                "UPDATE task SET activity_limited=1 WHERE number=? "
                "AND activity_limited=0",
                (number,),
            )
            return
        sql(
            "INSERT INTO activity(number,kind,data) VALUES(?,?,?)",
            (number, entry.kind, data),
        )


def feed(files: Files, number: int) -> dict[str, object]:
    with files.engine.file_access(number) as (db, _, now):
        files.expire_activity(db, now)
        sql = db.connection().exec_driver_sql
        limited = sql(
            "SELECT activity_limited FROM task WHERE number=?", (number,)
        ).scalar_one()
        entries: list[dict[str, object]] = [
            json.loads(row[0])
            for row in sql(
                "SELECT data FROM activity WHERE number=? ORDER BY id", (number,)
            )
        ]
        return {
            "source": "worker",
            "entries": entries,
            "limited": bool(limited) or any(item["truncated"] for item in entries),
        }
