"""FastAPI-compatible event values for generator endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .responses import EventSourceResponse, _event_lines

__all__ = ["EventSourceResponse", "ServerSentEvent", "format_sse_event"]

KEEPALIVE_COMMENT = b": ping\n\n"
_PING_INTERVAL = 15.0


def _validate(event, id, retry):
    for key, value in (("event", event), ("id", id)):
        if value is not None and (
            not isinstance(value, str) or "\r" in value or "\n" in value
        ):
            raise ValueError(f"SSE {key!r} must be a single line")
    if id is not None and "\0" in id:
        raise ValueError("SSE 'id' must not contain null characters")
    if retry is not None and (type(retry) is not int or retry < 0):
        raise ValueError("SSE retry must be a nonnegative integer")


def _validate_event(item):
    _validate(item.event, item.id, item.retry)
    if item.raw_data is not None and item.data is not None:
        raise ValueError("Cannot set both 'data' and 'raw_data' on a ServerSentEvent")
    for name in ("raw_data", "comment"):
        value = getattr(item, name)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"SSE {name!r} must be text")
    return item


try:
    from pydantic import BaseModel, model_validator
except ImportError:

    @dataclass(kw_only=True)
    class ServerSentEvent:
        data: Any = None
        raw_data: str | None = None
        event: str | None = None
        id: str | None = None
        retry: int | None = None
        comment: str | None = None

        def __post_init__(self):
            _validate_event(self)
else:

    class ServerSentEvent(BaseModel):
        data: Any = None
        raw_data: str | None = None
        event: str | None = None
        id: str | None = None
        retry: int | None = None
        comment: str | None = None

        @model_validator(mode="after")
        def validate_event(self):
            return _validate_event(self)


def format_sse_event(
    *,
    data_str: str | None = None,
    event: str | None = None,
    id: str | None = None,
    retry: int | None = None,
    comment: str | None = None,
) -> bytes:
    _validate(event, id, retry)
    lines = []
    if comment is not None:
        lines.extend(f": {line}" for line in _event_lines(comment))
    if event is not None:
        lines.append(f"event: {event}")
    if data_str is not None:
        lines.extend(f"data: {line}" for line in _event_lines(data_str))
    if id is not None:
        lines.append(f"id: {id}")
    if retry is not None:
        lines.append(f"retry: {retry}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")
