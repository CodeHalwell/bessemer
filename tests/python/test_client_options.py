"""TestClient options through the native server and the FastAPI reference."""

import asyncio
import threading
import unittest
from importlib.util import find_spec

import bessemer
from bessemer.testclient import TestClient


class ClientContract(unittest.TestCase):
    api = bessemer
    client = TestClient

    def test_scope_address_and_urls(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/scope")
        async def details(request: api.Request):
            return {
                "client": [request.client.host, request.client.port],
                "peer": request.scope["client"],
                "path": request.scope["path"],
                "root": request.scope["root_path"],
                "base": str(request.base_url),
                "url": str(request.url),
                "for": str(request.url_for("details")),
            }

        with self.client(
            app,
            root_path="/proxy",
            client=("example", 4310),
            base_url="https://testserver",
            backend="asyncio",
        ) as client:
            for path in ("/scope", "/proxy/scope"):
                with self.subTest(path=path):
                    self.assertEqual(
                        client.get(path + "?a=1").json(),
                        {
                            "client": ["example", 4310],
                            "peer": ["example", 4310],
                            "path": path,
                            "root": "/proxy",
                            "base": "https://testserver/proxy/",
                            "url": "https://testserver" + path + "?a=1",
                            "for": "https://testserver/proxy/scope",
                        },
                    )
            schema = client.get("/openapi.json").json()
            self.assertIn({"url": "/proxy"}, schema["servers"])

    def test_build_send_and_extensions(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/inspect")
        async def inspect_request(request: api.Request):
            return [
                request.headers["x-default"],
                request.headers["x-edit"],
                request.cookies["k"],
                request.query_params["q"],
                await request.json(),
                "example" in request.scope["extensions"],
            ]

        with self.client(
            app, cookies={"k": "1"}, headers={"X-Default": "default"}
        ) as client:
            request = client.build_request(
                "post",
                "/inspect",
                json={"id": 1},
                params={"q": "a"},
                timeout=2,
                extensions={"example": 3},
            )
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers["Content-Type"], "application/json")
            self.assertEqual(request.read(), b'{"id":1}')
            self.assertEqual(request.extensions["timeout"]["read"], 2)
            self.assertEqual(str(request.url), "http://testserver/inspect?q=a")
            request.headers["X-Edit"] = "changed"
            response = client.send(request, stream=True)
            self.assertIs(response.request, request)
            self.assertEqual(response.request.extensions["example"], 3)
            self.assertFalse(response.is_closed)
            response.read()
            self.assertTrue(response.is_closed)
            self.assertEqual(
                response.json(), ["default", "changed", "1", "a", {"id": 1}, False]
            )

    def test_query_method_and_metadata(self):
        api = self.api
        app = api.FastAPI()

        @app.api_route("/items", methods=["QUERY"])
        async def items(request: api.Request):
            return [request.method, await request.json()]

        with self.client(app) as client:
            result = client.query("/items", json={"a": 1}, extensions={"memo": 9})
            self.assertEqual(result.request.extensions["memo"], 9)
            self.assertEqual(result.json(), ["QUERY", {"a": 1}])

    @unittest.skipUnless(find_spec("httpx2"), "HTTPX2 optional")
    def test_client_sse(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/events")
        async def events(request: api.Request):
            return api.Response(
                "event: note\nid: 8\ndata: " + request.headers["accept"] + "\n\n",
                media_type="text/event-stream",
            )

        with self.client(app) as client, client.sse("/events") as source:
            (event,) = source
            self.assertEqual(
                (event.event, event.id, event.data), ("note", "8", "text/event-stream")
            )

    def test_websocket_address_and_root(self):
        api = self.api
        app = api.FastAPI()

        @app.websocket("/events")
        async def events(ws: api.WebSocket):
            await ws.accept()
            await ws.send_json([ws.scope["root_path"], ws.client.host, ws.client.port])
            await ws.close()

        with (
            self.client(app, root_path="/root", client=("example", 97)) as client,
            client.websocket_connect("/events") as ws,
        ):
            self.assertEqual(ws.receive_json(), ["/root", "example", 97])

    def test_unhandled_errors_are_raised_only_when_requested(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/broken")
        async def broken():
            raise ValueError("raised by the handler")

        @app.get("/forbidden")
        def forbidden():
            raise api.HTTPException(403, "forbidden")

        @app.exception_handler(KeyError)
        async def handle(request, exc):
            return api.Response(status_code=404)

        @app.get("/absent")
        def absent():
            raise KeyError("gone")

        with self.client(app, raise_server_exceptions=True) as client:
            with self.assertRaisesRegex(ValueError, "raised by the handler"):
                client.get("/broken")
            self.assertEqual(client.get("/forbidden").status_code, 403)
            self.assertEqual(client.get("/absent").status_code, 404)
        with self.client(app, raise_server_exceptions=False) as client:
            self.assertTrue(client.get("/broken").is_server_error)

    def test_request_auth_and_buffered_response_helpers(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/read")
        async def read(request: api.Request):
            response = api.Response(
                request.headers.get("authorization", "none") + "\nend\n",
                media_type="text/plain",
            )
            response.set_cookie("one", "1")
            response.set_cookie("two", "2")
            return response

        with self.client(app) as client:
            result = client.get("/read", auth=("a", "b"))
            self.assertEqual(result.url.path, "/read")
            self.assertEqual(result.read(), b"Basic YTpi\nend\n")
            self.assertEqual(b"".join(result.iter_bytes(2)), result.content)
            self.assertEqual("".join(result.iter_text(2)), result.text)
            self.assertEqual(len(result.headers.get_list("Set-Cookie")), 2)
            self.assertFalse(result.is_error)
            self.assertTrue(client.get("/absent").is_client_error)
            with client.stream("GET", "/read", auth=None) as streamed:
                self.assertEqual(list(streamed.iter_lines()), ["none", "end"])


if find_spec("fastapi") and (find_spec("httpx2") or find_spec("httpx")):
    import fastapi
    from fastapi.testclient import TestClient as ReferenceClient

    class FastAPIClientContract(ClientContract):
        api = fastapi
        client = ReferenceClient


class NativeClientOptions(unittest.TestCase):
    def test_stream_before_completion_redirect_and_concurrent_request(self):
        app = bessemer.App()
        release = threading.Event()
        closed = threading.Event()

        @app.get("/start")
        async def start():
            return bessemer.RedirectResponse("https://testserver/lines")

        @app.get("/scheme")
        async def scheme(request: bessemer.Request):
            return request.scheme

        @app.get("/lines", response_class=bessemer.StreamingResponse)
        async def lines(request: bessemer.Request):
            try:
                yield request.scheme.encode() + b"\n"
                while not release.is_set():
                    await asyncio.sleep(0.005)
                yield b"\xc3"
                yield b"\xa9\r"
                yield b"\nlast"
            finally:
                closed.set()

        with TestClient(app, timeout=2, raise_server_exceptions=True) as client:
            try:
                with client.stream("GET", "/start") as response:
                    self.assertEqual(len(response.history), 1)
                    self.assertTrue(response.history[0].is_closed)
                    items = response.iter_lines()
                    self.assertEqual(next(items), "https")
                    self.assertFalse(closed.is_set())
                    self.assertIsNone(client._context.active)
                    self.assertEqual(client.get("/scheme").json(), "http")
                    release.set()
                    self.assertEqual(list(items), ["é", "last"])
                    self.assertTrue(response.is_closed)
            finally:
                release.set()

    def test_stream_timeout_and_early_exit_cancel_the_generator(self):
        app = bessemer.App()
        closed = threading.Event()

        completed = threading.Event()

        @app.get("/lines")
        async def lines():
            try:
                yield 1
                # Native HTTP/1 detects an abandoned reply on subsequent writes.
                for _ in range(10):
                    await asyncio.sleep(0.25)
                    yield 2
                completed.set()
            finally:
                closed.set()

        with TestClient(app) as client:
            for timeout in (None, 0.1):
                closed.clear()
                with client.stream("GET", "/lines", timeout=timeout) as response:
                    chunks = response.iter_bytes()
                    self.assertEqual(next(chunks), b"1\n")
                    if timeout:
                        with self.assertRaises(TimeoutError):
                            next(chunks)
                self.assertTrue(response.is_closed)
                self.assertTrue(closed.wait(2))
                self.assertFalse(completed.is_set())
                self.assertEqual(client.get("/openapi.json").status_code, 200)

    def test_send_stream_failure_restores_the_original_exception(self):
        app = bessemer.App()
        release = threading.Event()

        @app.get("/broken")
        async def broken():
            yield "first"
            while not release.is_set():
                await asyncio.sleep(0.005)
            raise ValueError("stream source failed")

        with TestClient(app, raise_server_exceptions=True, timeout=2) as client:
            response = client.send(client.build_request("GET", "/broken"), stream=True)
            chunks = response.iter_lines()
            try:
                self.assertEqual(next(chunks), '"first"')
                self.assertEqual(client.get("/openapi.json").status_code, 200)
                release.set()
                with self.assertRaisesRegex(ValueError, "stream source failed"):
                    next(chunks)
                self.assertTrue(response.is_closed)
            finally:
                release.set()
                response.close()

    def test_shared_app_keeps_client_metadata_isolated(self):
        app = bessemer.App(docs_url="/docs")

        @app.get("/check")
        async def check(request: bessemer.Request):
            return [
                request.client.host,
                request.scope["root_path"],
                request.headers.get("authorization"),
            ]

        with (
            TestClient(
                app, client=("example", 23), root_path="/private", auth=("a", "b")
            ) as custom,
            TestClient(app) as plain,
        ):
            self.assertEqual(
                custom.get("/check").json(), ["example", "/private", "Basic YTpi"]
            )
            self.assertEqual(plain.get("/check").json(), ["127.0.0.1", "", None])
            self.assertEqual(
                custom.get("/check", auth=None).json(), ["example", "/private", None]
            )
            self.assertNotIn("/private", plain.get("/openapi.json").text)
            self.assertIn("/private/openapi.json", custom.get("/docs").text)
        self.assertNotIn("servers", app.openapi())

    def test_downgrade_drops_credentials_and_foreign_redirects_stop(self):
        app = bessemer.App()

        @app.get("/start")
        async def start():
            return bessemer.RedirectResponse("http://testserver/end")

        @app.get("/end")
        async def end(request: bessemer.Request):
            return {"auth": request.headers.get("authorization")}

        @app.get("/external")
        async def external():
            return bessemer.RedirectResponse("https://elsewhere.invalid/")

        with TestClient(app, base_url="https://testserver", auth=("a", "b")) as client:
            self.assertEqual(client.get("/start").json(), {"auth": None})
            self.assertEqual(client.get("/end").json(), {"auth": "Basic YTpi"})
            self.assertEqual(client.get("/external").status_code, 307)
            with self.assertRaises(ValueError):
                client.get("https://elsewhere.invalid/")

    def test_stream_error_propagates_once_without_retaining_the_exception(self):
        app = bessemer.App()
        requests = []

        @app.get("/broken")
        async def broken(request: bessemer.Request):
            requests.append(request)
            yield "first"
            raise RuntimeError("source failed")

        with TestClient(app, raise_server_exceptions=True) as client:
            client.get("/openapi.json")
            with self.assertRaisesRegex(RuntimeError, "source failed"):
                client.get("/broken")
            self.assertIsNone(client._context.active)
            self.assertEqual(client.get("/openapi.json").status_code, 200)
        self.assertEqual(len(requests), 1)
        self.assertIsNone(requests[0]._testclient_exchange.error)

    def test_https_redirect_prefix_and_native_body_limit(self):
        from bessemer.middleware import HTTPSRedirectMiddleware

        app = bessemer.App()
        app.add_middleware(HTTPSRedirectMiddleware)

        @app.get("/check")
        async def check(request: bessemer.Request):
            return str(request.url)

        @app.post("/echo")
        async def echo(request: bessemer.Request):
            return len(await request.body())

        with TestClient(
            app,
            root_path="/proxy",
            server_options={"max_body_size": 16},
            raise_server_exceptions=True,
        ) as client:
            response = client.get("/proxy/check")
            self.assertEqual(response.json(), "https://testserver/proxy/check")
            self.assertEqual(len(response.history), 1)
            self.assertEqual(
                client.post("/proxy/echo", content=b"A" * 17).status_code, 413
            )

    def test_external_prepared_url_and_unsupported_transport_options_fail(self):
        app = bessemer.App()
        with TestClient(app) as client:
            request = client.build_request("GET", "/openapi.json")
            request.url = "https://elsewhere.invalid/"
            with self.assertRaises(ValueError):
                client.send(request)
            with self.assertRaises(ValueError):
                client.get("/openapi.json", extensions={"target": b"/other"})
            with self.assertRaises(ValueError):
                client.get(
                    "/openapi.json", extensions={"timeout": {"read": 1, "write": 2}}
                )
            client.get("/openapi.json", extensions={"timeout": {"read": 7}})
            self.assertEqual(client._connection.timeout, 7)

    @unittest.skipUnless(find_spec("httpx2"), "HTTPX2 optional")
    def test_send_httpx_request(self):
        import httpx2

        with TestClient(bessemer.App()) as client:
            req = httpx2.Request("GET", "http://testserver/openapi.json")
            response = client.send(req)
            self.assertIs(response.request, req)
            self.assertEqual(response.status_code, 200)
            remote = httpx2.Request("GET", "http://elsewhere.example/")
            with self.assertRaises(ValueError):
                client.send(remote, auth=("name", "key"))
            self.assertNotIn("authorization", remote.headers)

    def test_invalid_client_options_fail_explicitly(self):
        app = bessemer.App()
        for options in (
            {"backend": "trio"},
            {"backend_options": {"debug": True}},
            {"client": ("host", -1)},
            {"root_path": "relative"},
            {"server_options": {"_testclient": object()}},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                TestClient(app, **options)
