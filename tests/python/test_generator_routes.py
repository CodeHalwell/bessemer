"""Generator path operations, item validation and request-owned stream cleanup."""

import asyncio
import contextvars
import json
import threading
import unittest
from collections.abc import AsyncIterator, Iterator
from importlib.util import find_spec
from unittest.mock import patch

import bessemer
from bessemer import sse
from bessemer.exceptions import ResponseValidationError
from bessemer.responses import StreamingResponse
from bessemer.testclient import TestClient
from bessemer.worker import Worker


class GeneratorContract(unittest.TestCase):
    api = bessemer
    client = TestClient
    sse = sse
    raw = StreamingResponse

    def test_sync_json_lines_and_raw_async_bytes(self):
        app = self.api.FastAPI()

        @app.get("/lines", status_code=201)
        def lines():
            yield {"amount": 1, "name": "one"}
            yield "two"
            yield float("inf")

        @app.get("/raw", response_class=self.raw)
        async def raw() -> AsyncIterator[bytes]:
            yield b"raw"
            yield b" bytes"

        paths = app.openapi()["paths"]
        response = paths["/lines"]["get"]["responses"]["201"]
        self.assertEqual(response["content"]["application/jsonl"]["itemSchema"], {})
        self.assertNotIn("content", paths["/raw"]["get"]["responses"]["200"])
        with self.client(app) as client:
            result = client.get("/lines")
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.headers["content-type"], "application/jsonl")
            self.assertEqual(
                result.content, b'{"amount": 1, "name": "one"}\n"two"\nnull\n'
            )
            self.assertEqual(client.get("/raw").content, b"raw bytes")

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_async_json_lines_validate_each_item_and_exclude_fields(self):
        from pydantic import BaseModel, Field

        class Product(BaseModel):
            number: int = Field(serialization_alias="id")
            note: str | None = None

        app = self.api.FastAPI()

        @app.get("/items", response_model_exclude_none=True)
        async def items() -> AsyncIterator[Product]:
            yield {"number": "2", "internal": True}
            yield Product(number=3, note="three")

        with self.client(app) as client:
            response = client.get("/items")
            self.assertEqual(response.content, b'{"id":2}\n{"id":3,"note":"three"}\n')
        schema = app.openapi()
        media = schema["paths"]["/items"]["get"]["responses"]["200"]["content"]
        item = media["application/jsonl"]["itemSchema"]
        if "$ref" in item:
            item = schema["components"]["schemas"][item["$ref"].rsplit("/", 1)[1]]
        self.assertEqual(set(item["properties"]), {"id", "note"})

    def test_sync_event_stream_sends_data_raw_text_and_comments(self):
        app = self.api.FastAPI()
        event = self.sse.ServerSentEvent

        @app.post("/events", response_class=self.sse.EventSourceResponse)
        def events() -> Iterator[event]:
            yield event(data="hello", event="update", id="1", retry=0)
            yield event(comment="one\r\ntwo", raw_data="first\nlast\n")
            yield {"value": 2}

        with self.client(app) as client:
            response = client.post("/events")
            self.assertEqual(response.headers["cache-control"], "no-cache")
            self.assertEqual(response.headers["x-accel-buffering"], "no")
            self.assertTrue(
                response.headers["content-type"].startswith("text/event-stream")
            )
            self.assertEqual(
                response.content,
                b'event: update\ndata: "hello"\nid: 1\nretry: 0\n\n'
                b": one\n: two\ndata: first\ndata: last\ndata: \n\n"
                b'data: {"value": 2}\n\n',
            )

    def test_async_typed_events_and_explicit_data_frames(self):
        app = self.api.FastAPI()

        @app.get("/events", response_class=self.sse.EventSourceResponse)
        async def events() -> AsyncIterator[int]:
            yield 1
            yield self.sse.ServerSentEvent(raw_data="done")

        with self.client(app) as client:
            self.assertEqual(
                client.get("/events").content, b"data: 1\n\ndata: done\n\n"
            )
        paths = app.openapi()["paths"]
        media = paths["/events"]["get"]["responses"]["200"]["content"]
        item = media["text/event-stream"]["itemSchema"]
        self.assertEqual(item["required"], ["data"])
        self.assertEqual(item["properties"]["data"]["contentSchema"]["type"], "integer")

    def test_invalid_event_fields_fail_before_serialization(self):
        for values in (
            {"id": "a\x00"},
            {"event": "bad\n"},
            {"retry": -1},
            {"raw_data": "x", "data": 4},
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.sse.ServerSentEvent(**values)


if find_spec("fastapi") and (find_spec("httpx2") or find_spec("httpx")):
    import fastapi
    from fastapi import sse as fastapi_sse
    from fastapi.responses import StreamingResponse as ReferenceStream
    from fastapi.testclient import TestClient as ReferenceClient

    class FastAPIGeneratorContract(GeneratorContract):
        api = fastapi
        client = ReferenceClient
        sse = fastapi_sse
        raw = ReferenceStream


class Admission:
    @staticmethod
    def store(data):
        return data


def pull(stream):
    return stream.next_budgeted(Admission()).result(timeout=3)


class GeneratorCleanup(unittest.TestCase):
    def test_failed_item_unwinds_source_and_dependency(self):
        app = bessemer.App()
        events = []

        async def dependency():
            try:
                yield "resource"
            except ResponseValidationError as error:
                events.append(error.errors()[0]["loc"][0])
                raise
            finally:
                events.append("dependency")

        @app.get("/", dependencies=[bessemer.Depends(dependency)])
        async def numbers() -> AsyncIterator[int]:
            try:
                yield 1
                yield "not a number"
            finally:
                events.append("source")

        with Worker(app) as worker:
            stream = worker.submit(0, {}).result(timeout=3)[1]
            self.assertEqual(pull(stream), b"1\n")
            with self.assertRaisesRegex(RuntimeError, "streaming response failed"):
                pull(stream)
            self.assertEqual(events, ["source", "response", "dependency"])
            self.assertNotIn(stream, worker._streams)

    def test_sync_and_async_heartbeats_close_in_the_original_context(self):
        for sync in (True, False):
            with self.subTest(sync=sync):
                self.check_close(sync)

    def check_close(self, sync):
        app = bessemer.App()
        started = threading.Event()
        release = threading.Event()
        events = []
        context = contextvars.ContextVar("value")

        def blocking():
            token = context.set(1)
            try:
                started.set()
                release.wait(timeout=3)
                yield 1
            finally:
                context.reset(token)
                events.append("sync closed")

        async def waiting():
            token = context.set(1)
            try:
                started.set()
                await asyncio.sleep(60)
                yield 1
            finally:
                context.reset(token)
                events.append("async closed")

        app.get("/", response_class=sse.EventSourceResponse)(
            blocking if sync else waiting
        )
        with patch.object(sse, "_PING_INTERVAL", 0.01), Worker(app) as worker:
            stream = worker.submit(0, {}).result(timeout=3)[1]
            self.assertEqual(pull(stream), b": ping\n\n")
            self.assertTrue(started.wait(1))
            self.assertEqual(pull(stream), b": ping\n\n")
            closing = stream.close()
            if sync:
                self.assertFalse(closing.done())
            release.set()
            closing.result(timeout=3)
            self.assertEqual(events, ["sync closed" if sync else "async closed"])
            self.assertNotIn(stream, worker._streams)

    def test_injected_headers_and_stream_cleanup_order(self):
        app = bessemer.App()
        events = []

        async def resource(response: bessemer.Response):
            response.headers["X-Source"] = "dependency"
            try:
                yield "ready"
            finally:
                events.append("dependency")

        @app.get("/", dependencies=[bessemer.Depends(resource)])
        async def items(tasks: bessemer.BackgroundTasks):
            tasks.add_task(events.append, "background")
            try:
                yield 1
            finally:
                events.append("source")

        with Worker(app) as worker:
            status, stream, headers, _ = worker.submit(0, {}).result(timeout=3)
            self.assertEqual(status, 200)
            self.assertIn(("X-Source", "dependency"), headers)
            self.assertEqual(json.loads(pull(stream)), 1)
            self.assertIsNone(pull(stream))
            self.assertEqual(events, ["source", "background", "dependency"])
