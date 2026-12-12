"""Compile generator endpoints into ordinary worker-owned response streams."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import math
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Generator,
    Iterable,
    Iterator,
)
from dataclasses import replace
from typing import Any, get_args, get_origin

from .encoders import jsonable_encoder
from .request import ResponseValidationError, current_request
from .responses import EventSourceResponse, StreamingResponse
from .schema import response_adapter

_ORIGINS = (AsyncGenerator, AsyncIterable, AsyncIterator, Generator, Iterable, Iterator)
_END = object()


def _item_type(annotation):
    if get_origin(annotation) not in _ORIGINS:
        return None
    args = get_args(annotation)
    return args[0] if args else Any


def _finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite(item) for item in value]
    return value


def _json(value):
    encoded = jsonable_encoder(value)
    try:
        return json.dumps(encoded, allow_nan=False)
    except ValueError:
        return json.dumps(_finite(encoded), allow_nan=False)


def _event_bytes(item):
    from .sse import format_sse_event

    data = item.raw_data
    if item.data is not None:
        dump = getattr(item.data, "model_dump_json", None)
        data = dump() if dump is not None else _json(item.data)
    return format_sse_event(
        data_str=data,
        event=item.event,
        id=item.id,
        retry=item.retry,
        comment=item.comment,
    )


class StreamPlan:
    def __init__(self, route, annotation):
        self.response_class = route.response_class
        self.media = "application/jsonl"
        self.item = (
            _item_type(annotation)
            if route.response_model is inspect.Parameter.empty
            else None
        )
        if self.response_class is not None:
            if not issubclass(self.response_class, StreamingResponse):
                raise ValueError(
                    f"{route.path}: a generator requires a streaming response class"
                )
            if issubclass(self.response_class, EventSourceResponse):
                from .sse import ServerSentEvent

                self.media = "text/event-stream"
                if isinstance(self.item, type) and issubclass(
                    self.item, ServerSentEvent
                ):
                    self.item = None
            else:
                self.media = None
                self.item = None
        self.adapter = response_adapter(self.item)
        self.options = route.response_model_options or {"by_alias": True}
        self.status = route.status_code if route.status_explicit else None

    def encode(self, item):
        if self.adapter is None:
            return _json(item).encode("utf-8")
        try:
            value = self.adapter.validate_python(item, from_attributes=True)
            if hasattr(self.adapter, "dump_json"):
                return self.adapter.dump_json(value, warnings="error", **self.options)
            return _json(
                self.adapter.dump_python(value, mode="json", by_alias=True)
            ).encode("utf-8")
        except (ValueError, TypeError) as error:
            from .worker import Worker

            raise ResponseValidationError(
                Worker._details(error, ["response"], "Invalid response"), body=item
            ) from error

    def chunk(self, item):
        if self.media == "application/jsonl":
            return self.encode(item) + b"\n"
        from .sse import ServerSentEvent, format_sse_event

        if isinstance(item, ServerSentEvent):
            return _event_bytes(item)
        return format_sse_event(data_str=self.encode(item).decode("utf-8"))

    def sync_items(self, source):
        try:
            for item in source:
                yield self.chunk(item)
        finally:
            source.close()

    async def async_items(self, source):
        try:
            async for item in source:
                yield self.chunk(item)
        finally:
            await source.aclose()

    def response(self, source, uses_response):
        injected = (
            getattr(current_request.get(), "_injected_response", None)
            if uses_response
            else None
        )
        status = (injected.status_code if injected is not None else None) or self.status
        options = {"status_code": status} if status else {}
        if self.media is None:
            response = self.response_class(content=source, **options)
        else:
            items = (
                self.async_items(source)
                if hasattr(source, "__aiter__")
                else self.sync_items(source)
            )
            if self.media == "text/event-stream":
                items = Heartbeat(items)
                options["headers"] = {
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                }
            response = StreamingResponse(items, media_type=self.media, **options)
        if injected is not None:
            for name, value in injected.headers.raw:
                response.headers.append(name, value)
            response.background = injected.background
        return response

    def wrap(self, plan, uses_response):
        if plan.kind == "async_generator":

            async def respond(**kwargs):
                return self.response(plan.call(**kwargs), uses_response)

            return replace(plan, kind="async", call=respond)

        def respond(**kwargs):
            return self.response(plan.call(**kwargs), uses_response)

        return replace(plan, kind="sync", call=respond)


class Heartbeat:
    """Keep one pending read alive across pings, then drain it before closing."""

    def __init__(self, source):
        self.source = source
        self.asynchronous = hasattr(source, "__aiter__")
        self.pending = None
        self.context = None
        self.call_sync = None

    def __aiter__(self):
        return self

    async def step(self, close=False):
        try:
            if self.asynchronous:
                return (
                    await self.source.aclose()
                    if close
                    else await anext(self.source, _END)
                )
            call, args = (
                (self.source.close, ()) if close else (next, (self.source, _END))
            )
            return await self.call_sync(
                call, args, {}, None, execution_context=self.context
            )
        except BaseException as error:  # noqa: BLE001
            return error

    def schedule(self, *, close=False):
        if self.context is None:
            self.context = contextvars.copy_context()
        return asyncio.create_task(
            self.step(close), context=self.context if self.asynchronous else None
        )

    async def __anext__(self):
        from . import sse

        if self.pending is None:
            self.pending = self.schedule()
        done, _ = await asyncio.wait((self.pending,), timeout=sse._PING_INTERVAL)
        if not done:
            return sse.KEEPALIVE_COMMENT
        task, self.pending = self.pending, None
        item = task.result()
        if item is _END:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        if self.pending is not None:
            self.pending.cancel()
            await asyncio.gather(self.pending, return_exceptions=True)
            self.pending = None
        if self.context is not None:
            error = await self.schedule(close=True)
            if isinstance(error, BaseException):
                raise error
