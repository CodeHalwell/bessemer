"""External ASGI server contracts and delivery/cancellation regression tests."""

import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager, nullcontext
from importlib.util import find_spec
from pathlib import Path

import bessemer
from test_fastapi_reference import reference_installed

has_server = find_spec("starlette")
has_client = has_server and find_spec("httpx2")
if has_client:
    from starlette.testclient import TestClient


@unittest.skipUnless(has_client, "requires the ASGI test client")
class HostedContract(unittest.TestCase):
    api = bessemer

    def test_lifespan_and_delivery_order(self):
        api = self.api
        events = []

        @asynccontextmanager
        async def lifespan(app):
            events.append("startup")
            yield {"label": "hosted"}
            events.append("shutdown")

        async def resource():
            events.append("enter")
            try:
                yield 7
            finally:
                events.append("exit")

        app = api.FastAPI(lifespan=lifespan)
        dependency = api.Depends(resource, scope="request")

        @app.get("/items/{item:int}")
        async def read(
            item: int,
            request: api.Request,
            tasks: api.BackgroundTasks,
            value=dependency,
        ):
            tasks.add_task(events.append, "background")
            return [request.state.label, item, value]

        with TestClient(app) as client:
            self.assertEqual(client.get("/items/no").status_code, 404)
            self.assertEqual(client.get("/items/5").json(), ["hosted", 5, 7])
            self.assertEqual(events, ["startup", "enter", "background", "exit"])
        self.assertEqual(events[-1], "shutdown")

    def test_prefixed_document_and_application_middleware(self):
        class Mark:
            def __init__(self, app):
                self.app = app

            async def __call__(self, scope, receive, send):
                async def mark(event):
                    if event["type"] == "http.response.start":
                        event.setdefault("headers", []).append(
                            (b"x-middleware", b"yes")
                        )
                    await send(event)

                await self.app(scope, receive, mark)

        app = self.api.FastAPI(docs_url="/docs")
        app.add_middleware(Mark)
        with TestClient(app, root_path="/prefix") as client:
            for path in ("/docs", "/openapi.json", "/missing"):
                self.assertEqual(client.get(path).headers["x-middleware"], "yes")
            self.assertIn("/prefix/openapi.json", client.get("/docs").text)
            self.assertEqual(
                client.get("/openapi.json").json()["servers"][0]["url"], "/prefix"
            )

    def test_http_middleware_precedes_binding_and_routing(self):
        api = self.api
        app = api.FastAPI()

        @app.middleware("http")
        async def gate(request, call_next):
            if not request.headers.get("x-pass"):
                return api.Response(status_code=401)
            await request.body()
            result = await call_next(request)
            result.headers["x-checked"] = "yes"
            return result

        @app.post("/data")
        async def data(value: dict, number: int):
            return [value, number]

        with TestClient(app) as client:
            for path in (
                "/data?number=bad",
                "/data?number=1",
                "/missing",
                "/openapi.json",
            ):
                self.assertEqual(client.post(path, content=b"{").status_code, 401)
            headers = {"x-pass": "yes"}
            self.assertEqual(
                client.get("/openapi.json", headers=headers).headers["x-checked"], "yes"
            )
            response = client.post("/data?number=4", headers=headers, json={"a": 1})
            self.assertEqual(response.json(), [{"a": 1}, 4])

    def test_custom_router_error(self):
        api = self.api
        app = api.FastAPI()

        @app.exception_handler(404)
        def missing(request, exc):
            return api.Response(request.url.path, status_code=exc.status_code)

        with TestClient(app) as client:
            response = client.get("/missing")
            self.assertEqual((response.status_code, response.text), (404, "/missing"))

    def test_override_rebinds_inputs(self):
        api = self.api

        async def dep(q: int):
            return q

        async def other(value: int):
            return value

        for lifespan in (True, False):
            app = api.FastAPI()
            marker = api.Depends(dep)

            @app.get("/query")
            async def query(q=marker):
                return q

            client = TestClient(app)
            with (
                self.subTest(lifespan=lifespan),
                client if lifespan else nullcontext(client),
            ):
                self.assertEqual(client.get("/query?q=1").json(), 1)
                app.dependency_overrides[dep] = other
                self.assertEqual(client.get("/query?value=3").json(), 3)
                app.dependency_overrides.clear()
                self.assertEqual(client.get("/query?q=4").json(), 4)

    def test_file_upload_and_synchronous_handler(self):
        api = self.api
        app = api.FastAPI()
        seen = []

        @app.post("/upload")
        def upload(data: api.UploadFile):
            seen.append(data.file)
            return [data.filename, data.file.read().decode()]

        with TestClient(app) as client:
            response = client.post(
                "/upload", files={"data": ("example.txt", b"contents")}
            )
            self.assertEqual(response.json(), ["example.txt", "contents"])
        self.assertTrue(seen[0].closed)

    def test_routes_without_lifespan_and_bodyless_responses(self):
        app = self.api.FastAPI()

        @app.post("/items", status_code=204)
        async def empty():
            return None

        client = TestClient(app)
        response = client.post("/items")
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertNotIn("content-length", response.headers)
        self.assertEqual(client.get("/items").status_code, 405)


if reference_installed and has_client:
    import fastapi

    class FastAPIHostedContract(HostedContract):
        api = fastapi


@unittest.skipUnless(has_client, "requires the ASGI test client")
class HostedControls(unittest.TestCase):
    def test_security_controls_and_route_limits(self):
        app = bessemer.App(allowed_hosts=["testserver"])
        app.health()

        @app.post("/data", max_body_size=3)
        async def data(request: bessemer.Request):
            return (await request.body()).decode()

        with TestClient(app) as client:
            response = client.get("/healthz")
            self.assertTrue(response.headers["x-request-id"])
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertEqual(
                client.get("/healthz", headers={"host": "other"}).status_code, 400
            )
            self.assertEqual(client.post("/data", content=b"abc").json(), "abc")
            self.assertEqual(client.post("/data", content=b"abcd").status_code, 413)

    def test_native_settings_and_invalid_limits_rejected_before_startup(self):
        with self.assertRaisesRegex(ValueError, "api_key"):
            bessemer.App(api_key={"env": "BESSEMER_TEST_KEY"}).asgi()
        for name in (
            "max_body_size",
            "max_in_flight",
            "max_response_size",
            "request_timeout",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                bessemer.App().asgi(**{name: 0})

    def test_static_files_and_mounted_app(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "file.txt").write_text("data")
            Path(folder, ".hidden").write_text("private")
            app = bessemer.App()
            app.static("/assets", directory=folder)
            child = bessemer.App()

            @child.get("/entry")
            async def entry(request: bessemer.Request):
                return [request.app is child, request.scope["root_path"]]

            app.mount("/child", child)
            with TestClient(app) as client:
                self.assertEqual(client.get("/assets/file.txt").text, "data")
                self.assertEqual(client.get("/assets/.hidden").status_code, 404)
                self.assertEqual(client.get("/child/entry").json(), [True, "/child"])

    def test_handler_timeout_and_next_request(self):
        app = bessemer.App()
        app.health()

        @app.get("/timeout", timeout=0.01)
        async def wait():
            await asyncio.Future()

        with TestClient(app.asgi(max_in_flight=1)) as client:
            self.assertEqual(client.get("/timeout").status_code, 504)
            self.assertEqual(client.get("/healthz").status_code, 200)


@unittest.skipUnless(has_server, "requires Starlette")
class HostedDelivery(unittest.IsolatedAsyncioTestCase):
    async def call(self, app, path, send=None, receive=None):
        messages = []
        queue = asyncio.Queue()
        queue.put_nowait({"type": "http.request", "body": b""})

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
            await app(scope, receive or queue.get, send or record)
        return messages

    async def test_capacity_held_through_cancelled_handler_cleanup(self):
        started, closing, release = (asyncio.Event() for _ in range(3))
        app = bessemer.App()
        app.health()

        @app.get("/wait")
        async def wait():
            try:
                started.set()
                await asyncio.Future()
            finally:
                closing.set()
                await release.wait()

        host = app.asgi(max_in_flight=1)
        async with asyncio.timeout(3):
            task = asyncio.create_task(self.call(host, "/wait"))
            await started.wait()
            task.cancel()
            await closing.wait()
            try:
                self.assertEqual((await self.call(host, "/healthz"))[0]["status"], 503)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual((await self.call(host, "/healthz"))[0]["status"], 200)

    async def test_disconnect_closes_idle_stream(self):
        closed = []
        app = bessemer.App()
        queue = asyncio.Queue()
        queue.put_nowait({"type": "http.request"})

        @app.get("/stream")
        async def stream():
            try:
                yield {"value": 1}
                await asyncio.Future()
            finally:
                closed.append(True)

        async def send(message):
            if message.get("body"):
                queue.put_nowait({"type": "http.disconnect"})

        await self.call(app, "/stream", send, queue.get)
        self.assertEqual(closed, [True])
