"""Bounded, string-only YAML. Never construct objects or expand references."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

import yaml
from yaml import events as ev
from yaml.reader import ReaderError

_NULLS = {"", "~", "null", "Null", "NULL"}


@dataclass
class Node:
    line: int
    text: str | None = None
    fields: dict[str, Node] = field(default_factory=dict)
    items: list[Node] = field(default_factory=list)
    mapping: bool = False
    null: bool = False


class Invalid(ValueError):
    def __init__(self, line: int = 1):
        self.line = line


def _line(source: str, position: int) -> int:
    return source.count("\n", 0, position) + 1


def _event_line(event: ev.Event) -> int:
    return event.start_mark.line + 1 if event.start_mark else 1


def _read(events: Iterator[ev.Event], event: ev.Event, depth: int) -> Node:
    line = _event_line(event)
    if depth > 40 or not isinstance(event, (ev.ScalarEvent, ev.CollectionStartEvent)):
        raise Invalid(line)
    if event.anchor is not None or event.tag is not None:
        raise Invalid(line)
    if isinstance(event, ev.ScalarEvent):
        if re.search(r"[\x00\ud800-\udfff]", event.value):
            raise Invalid(line)
        # Only plain text can be null. A quoted "null" is a name.
        null = event.implicit[0] and event.value in _NULLS
        return Node(line, event.value, null=null)
    node = Node(line, mapping=isinstance(event, ev.MappingStartEvent))
    seen: set[str] = set()
    while not isinstance(child := next(events), ev.CollectionEndEvent):
        entry = _read(events, child, depth + 1)
        if not node.mapping:
            node.items.append(entry)
            continue
        key = entry.text
        if not key or key == "<<" or key.casefold() in seen:
            raise Invalid(entry.line)
        seen.add(key.casefold())
        value = _read(events, next(events), depth + 1)
        value.line = entry.line  # Point at the field, not its first child.
        node.fields[key] = value
    return node


def parse(data: bytes) -> Node:
    if len(data) > 256 * 1024:
        raise Invalid()
    data = data.removeprefix(b"\xef\xbb\xbf")
    try:
        source = data.decode("utf-8")
    except UnicodeDecodeError as error:
        before = data[: error.start].decode("utf-8")
        raise Invalid(_line(before, len(before))) from None
    # Other parsers disagree on whether these characters end a line.
    if odd := re.search("[\u0085\u2028\u2029\ufeff]|\r(?!\n)", source):
        raise Invalid(_line(source, odd.start()))
    try:
        events = yaml.parse(source, Loader=yaml.BaseLoader)
        next(events)
        start = next(events)
        if not isinstance(start, ev.DocumentStartEvent) or start.version or start.tags:
            raise Invalid(_event_line(start))
        root = _read(events, next(events), 1)
        next(events)
        if not isinstance(extra := next(events), ev.StreamEndEvent):
            raise Invalid(_event_line(extra))
        return root
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark
        raise Invalid(mark.line + 1 if mark else 1) from None
    except ReaderError as error:
        raise Invalid(_line(source, error.position)) from None
    except Invalid:
        raise
    except (yaml.YAMLError, ValueError, StopIteration, OverflowError, RecursionError):
        raise Invalid() from None
