"""HTTP admission, cleanup and lifespan resource ownership on an ASGI host."""

# ruff: noqa: B008 -- Dependencies are declared as default arguments.
import asyncio
import json
import unittest
from contextvars import ContextVar
from importlib.util import find_spec

from bessemer import App, Depends, Request

HAS_SERVER = find_spec("starlette") is not None


@unittest.skipUnless(HAS_SERVER, "requires Starlette")
class HostedAdmission(unittest.IsolatedAsyncioTestCase):
    async def call(self, host, path, *, receive=None, send=None):
        queue = asyncio.Queue()
        queue.put_nowait({"type": "http.request"})
        messages = []

        async def record(message):
            messages.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
        }
        async with asyncio.timeout(3):
            await host(scope, receive or queue.get, send or record)
        return messages

    async def health(self, host):
        return (await self.call(host, "/healthz"))[0]["status"]

    async def test_disconnect_after_a_poll_or_receive_drains_stream_and_dependencies(
        self,
    ):
        for mode in ("poll", "body", "waiting", "cancelled-waiter"):
            with self.subTest(mode=mode):
                await self._disconnect_stream(mode)

    async def _disconnect_stream(self, mode):
        events = []
        closing, release = asyncio.Event(), asyncio.Event()
        app = App()
        app.health()
        queue = asyncio.Queue()
        queue.put_nowait({"type": "http.request"})

        async def resource():
            try:
                yield
            finally:
                closing.set()
                await release.wait()
                events.append("resource closed")

        @app.get("/stream")
        async def stream(request: Request, dep=Depends(resource)):
            try:
                if mode == "poll":
                    self.assertFalse(await request.is_disconnected())
                else:
                    self.assertEqual((await request.receive())["type"], "http.request")
                if mode == "cancelled-waiter":
                    with self.assertRaises(TimeoutError):
                        async with asyncio.timeout(0):
                            await request.receive()
                yield {"row": 1}
                if mode in ("waiting", "cancelled-waiter"):
                    queue.put_nowait({"type": "http.disconnect"})
                    events.append((await request.receive())["type"])
                await asyncio.Future()
            finally:
                events.append("stream closed")

        async def send(message):
            if mode in ("poll", "body") and message.get("body"):
                queue.put_nowait({"type": "http.disconnect"})

        host = app.asgi(max_in_flight=1)
        task = asyncio.create_task(
            self.call(host, "/stream", receive=queue.get, send=send)
        )
        try:
            await asyncio.wait_for(closing.wait(), 1)
            self.assertEqual(await self.health(host), 503)
        finally:
            release.set()
            if not closing.is_set():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        task.result()
        expected = (
            ["http.disconnect"] if mode in ("waiting", "cancelled-waiter") else []
        )
        self.assertEqual(events, [*expected, "stream closed", "resource closed"])
        self.assertEqual(await self.health(host), 200)

    async def test_middleware_body_read_obeys_admission_deadline_and_disconnect(self):
        for kind in ("decorator", "class"):
            for disconnect in (True, False):
                with self.subTest(kind=kind, disconnect=disconnect):
                    await self._read_body(kind, disconnect)

    async def _read_body(self, kind, disconnect):
        from starlette.middleware.base import BaseHTTPMiddleware

        app = App()
        app.health()
        closing, release = asyncio.Event(), asyncio.Event()
        queue = asyncio.Queue()
        queue.put_nowait({"type": "http.request", "body": b"x", "more_body": True})
        if disconnect:
            queue.put_nowait({"type": "http.disconnect"})

        async def read(request, call_next):
            if request.url.path == "/body":
                try:
                    await request.body()
                finally:
                    closing.set()
                    await release.wait()
            return await call_next(request)

        if kind == "decorator":
            app.middleware("http")(read)
        else:
            app.add_middleware(BaseHTTPMiddleware, dispatch=read)

        host = app.asgi(max_in_flight=1, request_timeout=2 if disconnect else 0.1)
        task = asyncio.create_task(self.call(host, "/body", receive=queue.get))
        try:
            await asyncio.wait_for(closing.wait(), 1)
            self.assertEqual(await self.health(host), 503)
        finally:
            release.set()
            if not closing.is_set():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        responses = task.result()
        if disconnect:
            self.assertEqual(responses, [])
        else:
            self.assertEqual(responses[0]["status"], 504)
            self.assertIn(b"x-request-id", dict(responses[0]["headers"]))
        self.assertEqual(await self.health(host), 200)

    async def test_route_can_only_shorten_the_budget_measured_from_admission(self):
        app = App()
        calls = []

        @app.middleware("http")
        async def delay(request, call_next):
            if request.url.path == "/tight":
                await asyncio.sleep(0.03)
            return await call_next(request)

        @app.get("/tight", timeout=0.01)
        async def tight():
            calls.append("too late")
            return "unexpected"

        @app.get("/loose", timeout=30)
        async def loose():
            await asyncio.Future()

        host = app.asgi(max_in_flight=1, request_timeout=0.1)
        for path in ("/tight", "/loose"):
            self.assertEqual((await self.call(host, path))[0]["status"], 504)
        self.assertEqual(calls, [])

    async def test_deadline_stops_at_response_start(self):
        app = App()

        @app.get("/stream")
        async def stream():
            await asyncio.sleep(0.07)
            yield {"row": 1}

        messages = await self.call(app.asgi(request_timeout=0.04), "/stream")
        self.assertEqual(messages[0]["status"], 200)
        self.assertEqual(json.loads(messages[1]["body"]), {"row": 1})

    async def test_rebinding_preserves_unchanged_lifespan_dependencies(self):
        events = []
        app = App()

        async def resource():
            events.append("open")
            try:
                yield 1
            finally:
                events.append("close")

        async def value():
            return "original"

        async def override():
            return "replacement"

        @app.get("/read")
        async def read(handle=Depends(resource, scope="app"), data=Depends(value)):
            return [handle, data]

        host = app.asgi()
        async with host.lifespan(app):
            for replacement in (None, override, None):
                if replacement:
                    app.dependency_overrides[value] = replacement
                else:
                    app.dependency_overrides.clear()
                for _ in range(2):
                    messages = await self.call(host, "/read")
                    self.assertEqual(
                        json.loads(messages[1]["body"]),
                        [1, "replacement" if replacement else "original"],
                    )
                self.assertEqual(events, ["open"])
        self.assertEqual(events, ["open", "close"])

    async def test_app_override_rebinds_dependants_and_retires_old_values(self):
        app = App()
        events = []

        def provider(name):
            def dependency():
                events.append(("open", name))
                try:
                    yield name
                finally:
                    events.append(("close", name))

            return dependency

        db = provider("original")

        async def repository(value=Depends(db, scope="app")):
            return value

        @app.get("/read")
        async def read(repo=Depends(repository, scope="app")):
            return repo

        host = app.asgi()
        async with host.lifespan(app):
            for index in range(4):
                app.dependency_overrides[db] = provider(index)
                for _ in range(2):
                    messages = await self.call(host, "/read")
                    self.assertEqual(json.loads(messages[1]["body"]), index)
                self.assertEqual(events.count(("open", index)), 1)
                self.assertEqual(events.count(("close", index)), 0)
                if index:
                    self.assertEqual(events.count(("close", index - 1)), 1)
            app.dependency_overrides.clear()
            messages = await self.call(host, "/read")
            self.assertEqual(json.loads(messages[1]["body"]), "original")
            self.assertEqual(events[-1], ("close", 3))
            self.assertEqual(events.count(("open", "original")), 1)
        self.assertEqual(events[-1], ("close", "original"))
        self.assertEqual(len(events), 10)

    async def test_cancel_after_override_preparation_closes_in_original_context(self):
        app = App()
        events = []
        context = ContextVar("override")

        async def original():
            return "original"

        async def replacement():
            token = context.set("replacement")
            events.append("open")
            # Cancel the waiter after its preparation task has transferred
            # ownership of the exit stack, before the waiter resumes.
            asyncio.get_running_loop().call_soon(waiter.cancel)
            try:
                yield context.get()
            finally:
                context.reset(token)
                events.append("close")

        @app.get("/")
        async def read(value=Depends(original, scope="app")):
            return value

        host = app.asgi()

        async def request():
            async with host.session():
                self.fail("cancelled session should not be published")

        async with host.lifespan(app):
            app.dependency_overrides[original] = replacement
            waiter = asyncio.create_task(request())
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertEqual(events, ["open", "close"])
            app.dependency_overrides.clear()
            messages = await self.call(host, "/")
            self.assertEqual(json.loads(messages[1]["body"]), "original")
        self.assertEqual(events, ["open", "close"])

    async def test_superseded_app_override_stays_open_for_in_flight_requests(self):
        app = App()
        waiting, release = asyncio.Event(), asyncio.Event()
        events = []

        context = ContextVar("resource")

        async def original():
            return "original"

        async def replacement():
            token = context.set("replacement")
            events.append("open")
            try:
                yield context.get()
            finally:
                context.reset(token)
                events.append("close")

        @app.get("/read")
        async def read(value=Depends(original, scope="app")):
            if value == "replacement":
                waiting.set()
                await release.wait()
            return value

        host = app.asgi()
        async with host.lifespan(app):
            app.dependency_overrides[original] = replacement
            pending = asyncio.create_task(self.call(host, "/read"))
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                app.dependency_overrides.clear()
                messages = await self.call(host, "/read")
                self.assertEqual(json.loads(messages[1]["body"]), "original")
                self.assertEqual(events, ["open"])
            finally:
                release.set()
                messages = await pending
            self.assertEqual(json.loads(messages[1]["body"]), "replacement")
            self.assertEqual(events, ["open", "close"])
        self.assertEqual(events, ["open", "close"])
