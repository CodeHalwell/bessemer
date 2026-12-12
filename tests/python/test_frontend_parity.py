"""Application routes take precedence over frontend files."""

import asyncio
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

import bessemer
from bessemer.testclient import TestClient
from test_fastapi_reference import reference_installed


@unittest.skipUnless(find_spec("starlette"), "requires Starlette")
class FrontendContract(unittest.TestCase):
    api = bessemer
    client = TestClient

    def test_frontend_navigation_and_priority(self):
        app = self.api.FastAPI()
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "index.html").write_text("shell")
            Path(folder, "app.js").write_text("let ok=true")
            app.frontend("/", directory=folder)

            @app.get("/api")
            async def api():
                return {"ok": True}

            with self.client(app) as client:
                self.assertEqual(client.get("/api").json(), {"ok": True})
                self.assertEqual(client.get("/").text, "shell")
                self.assertEqual(client.get("/app.js").text, "let ok=true")
                for accept, status in [
                    ("text/html", 200),
                    ("text/html;q=0", 404),
                    ("application/json", 404),
                ]:
                    with self.subTest(accept=accept):
                        r = client.get("/account/profile", headers={"accept": accept})
                        self.assertEqual(r.status_code, status)
                        if status == 200:
                            self.assertEqual(r.text, "shell")

    def test_explicit_fallback_and_auto_404(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "index.html").write_text("shell")
            Path(folder, "404.html").write_text("missing")
            for fallback, content, status in [
                ("auto", "missing", 404),
                ("index.html", "shell", 200),
            ]:
                with self.subTest(fallback=fallback):
                    app = self.api.FastAPI()
                    router = self.api.APIRouter()
                    router.frontend("/ui", directory=folder, fallback=fallback)
                    app.include_router(router, prefix="/v1")
                    with self.client(app) as client:
                        result = client.get(
                            "/v1/ui/unknown", headers={"accept": "text/html"}
                        )
                        self.assertEqual(
                            (result.status_code, result.text), (status, content)
                        )

    def test_websocket_asgi_messages(self):
        events = iter(
            [{"type": "websocket.connect"}, {"type": "websocket.receive", "text": "ok"}]
        )
        sent = []

        async def receive():
            return next(events)

        async def send(message):
            sent.append(message)

        async def run():
            ws = self.api.WebSocket(
                scope={"type": "websocket", "path": "/chat", "headers": []},
                receive=receive,
                send=send,
            )
            await ws.accept()
            self.assertEqual(await ws.receive_text(), "ok")
            await ws.send_json({"value": 1})
            await ws.close()
            self.assertEqual(
                [m["type"] for m in sent],
                ["websocket.accept", "websocket.send", "websocket.close"],
            )
            self.assertEqual(sent[1]["text"], '{"value":1}')

        asyncio.run(run())

    def test_websocket_denial_extension(self):
        sent = []

        async def receive():
            return {"type": "websocket.connect"}

        async def send(message):
            sent.append(message)

        async def run():
            ws = self.api.WebSocket(
                scope={
                    "type": "websocket",
                    "path": "/chat",
                    "headers": [],
                    "extensions": {"websocket.http.response": {}},
                },
                receive=receive,
                send=send,
            )
            await ws.send_denial_response(self.api.Response("denied", status_code=401))
            self.assertEqual(sent[0]["status"], 401)
            self.assertEqual(sent[1]["body"], b"denied")

        asyncio.run(run())

    def test_responses_as_asgi_callables(self):
        from importlib import import_module

        api = self.api
        responses = import_module(api.__name__ + ".responses")

        async def run(response, expected):
            messages = []

            async def send(message):
                messages.append(message)

            async def receive():
                return {"type": "http.disconnect"}

            scope = {
                "type": "http",
                "asgi": {"spec_version": "2.4"},
                "headers": [],
                "method": "GET",
            }
            await response(scope, receive, send)
            self.assertEqual(messages[0]["status"], 200)
            self.assertEqual(b"".join(m["body"] for m in messages[1:]), expected)
            self.assertFalse(messages[-1].get("more_body"))

        tasks = api.BackgroundTasks()
        called = []
        tasks.add_task(called.append, 1)
        response = responses.JSONResponse({"a": 1}, background=tasks)
        asyncio.run(run(response, b'{"a":1}'))
        self.assertEqual(called, [1])
        asyncio.run(run(responses.StreamingResponse(iter(["foo", "bar"])), b"foobar"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "text.txt")
            path.write_bytes(b"hello")
            asyncio.run(run(responses.FileResponse(path), b"hello"))

    def test_upload_file_from_existing_stream(self):
        from io import BytesIO

        from starlette.datastructures import Headers

        async def run():
            file = self.api.UploadFile(
                BytesIO(),
                filename="x.txt",
                size=0,
                headers=Headers({"Content-Type": "text/plain"}),
            )
            self.assertEqual(file.content_type, "text/plain")
            await file.write(b"abc")
            await file.seek(0)
            self.assertEqual(await file.read(), b"abc")
            self.assertEqual(file.size, 3)
            await file.close()
            self.assertTrue(file.file.closed)
            unsized = self.api.UploadFile(file=BytesIO())
            await unsized.write(b"abc")
            self.assertIsNone(unsized.size)
            await unsized.close()

        asyncio.run(run())

    def test_response_extension_points(self):
        class Encoded(self.api.Response):
            media_type = "text/plain"

            def render(self, content):
                return content.upper().encode()

        response = Encoded("test")
        self.assertEqual(response.body, b"TEST")
        response.init_headers({"X-Trace": "ok"})
        self.assertEqual(response.headers["x-trace"], "ok")
        self.assertIn(
            (b"content-type", b"text/plain; charset=utf-8"), response.raw_headers
        )


if reference_installed:
    import fastapi
    from fastapi.testclient import TestClient as ReferenceClient

    class FastAPIFrontend(FrontendContract):
        api = fastapi
        client = ReferenceClient
