"""ASGI WebSocket events and HTTP denials on both native and ASGI sockets."""

import threading
import unittest
from importlib.util import find_spec

import bessemer
from bessemer.testclient import TestClient, WebSocketDenied
from bessemer.websockets import WebSocket, WebSocketState


class WebSocketDenialTests(unittest.TestCase):
    api = bessemer
    client = TestClient
    denial = WebSocketDenied

    def rejected(self, app):
        with (
            self.client(app) as client,
            self.assertRaises(self.denial) as caught,
            client.websocket_connect("/ws"),
        ):
            self.fail("unexpected upgrade")
        error = caught.exception
        return error.response if isinstance(error, WebSocketDenied) else error

    def test_json_response(self):
        from importlib import import_module

        responses = import_module(self.api.__name__ + ".responses")
        app = self.api.FastAPI()

        @app.websocket("/ws")
        async def deny(ws: self.api.WebSocket):
            self.assertIn("websocket.http.response", ws.scope["extensions"])
            await ws.send_denial_response(
                responses.JSONResponse(
                    {"detail": "sign in"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            )

        response = self.rejected(app)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
        self.assertEqual(response.json(), {"detail": "sign in"})

    def test_http_exception_preserves_headers_before_upgrade(self):
        app = self.api.FastAPI()

        @app.websocket("/ws")
        async def deny(ws: self.api.WebSocket):
            raise self.api.HTTPException(
                429, detail={"error": "too soon"}, headers={"Retry-After": "7"}
            )

        response = self.rejected(app)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "7")
        self.assertEqual(response.json(), {"detail": {"error": "too soon"}})

    def test_status_handler_wins_after_dependencies_unwind(self):
        api = self.api
        app = api.FastAPI()
        events = []

        async def resource():
            try:
                yield
            finally:
                events.append("exit")

        @app.exception_handler(api.HTTPException)
        async def by_class(ws, error):
            return api.Response("wrong handler", status_code=409)

        @app.exception_handler(403)
        async def by_status(ws, error):
            events.append((ws.scope["type"], error.detail))
            return api.Response("later", status_code=429, headers={"Retry-After": "5"})

        @app.websocket("/ws", dependencies=[api.Depends(resource)])
        async def deny(ws: api.WebSocket):
            raise api.HTTPException(403, "blocked")

        response = self.rejected(app)
        self.assertEqual(events, ["exit", ("websocket", "blocked")])
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "5")
        self.assertEqual(response.content, b"later")

    def test_handler_receives_exception_raised_during_dependency_cleanup(self):
        api = self.api
        app = api.FastAPI()

        async def guard():
            yield
            raise api.HTTPException(403, "expired")

        @app.exception_handler(api.HTTPException)
        async def reject(ws, error):
            return api.Response(error.detail, status_code=401)

        @app.websocket("/ws", dependencies=[api.Depends(guard)])
        async def listen(ws: api.WebSocket):
            pass

        response = self.rejected(app)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.content, b"expired")

    def test_sync_handler_matches_websocket_exception_subclass(self):
        api = self.api
        app = api.FastAPI()

        class Rejected(api.WebSocketException):
            pass

        @app.exception_handler(api.WebSocketException)
        def reject(ws, error):
            return api.Response(error.reason, status_code=403)

        @app.websocket("/ws")
        async def deny(ws: api.WebSocket):
            raise Rejected(1008, "no access")

        response = self.rejected(app)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.content, b"no access")

    def test_dependency_exception_handler_can_return_denial(self):
        api = self.api
        app = api.FastAPI()

        async def lookup():
            raise KeyError("room")

        @app.exception_handler(LookupError)
        async def unavailable(ws, error):
            return api.Response(error.args[0], status_code=404)

        @app.websocket("/ws", dependencies=[api.Depends(lookup)])
        async def listen(ws: api.WebSocket):
            self.fail("failed dependency must prevent upgrade")

        response = self.rejected(app)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.content, b"room")

    def test_auth_gate_runs_before_validation_of_later_and_parent_inputs(self):
        api = self.api
        app = api.FastAPI()
        events = []

        async def gate():
            events.append("gate")
            raise api.HTTPException(
                401, "token needed", headers={"WWW-Authenticate": "Bearer"}
            )

        access = api.Depends(gate)

        async def parent(required: int, token=access):
            events.append("parent")

        async def later(missing: int):
            events.append("later")

        @app.websocket("/ws", dependencies=[api.Depends(parent), api.Depends(later)])
        async def listen(ws: api.WebSocket):
            self.fail("access denied")

        response = self.rejected(app)
        self.assertEqual(events, ["gate"])
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")
        self.assertEqual(response.json(), {"detail": "token needed"})

    def test_typed_sends_require_an_accepted_socket(self):
        app = self.api.FastAPI()
        rejected = []

        async def try_sends(ws):
            for send, data in (
                (ws.send_text, "text"),
                (ws.send_bytes, b"bytes"),
                (ws.send_json, {"data": 42}),
            ):
                with self.assertRaises(RuntimeError):
                    await send(data)
            rejected.append(ws.application_state.name)

        @app.websocket("/ws")
        async def deny(ws: self.api.WebSocket):
            await try_sends(ws)
            await ws.send(
                {"type": "websocket.http.response.start", "status": 409, "headers": []}
            )
            await try_sends(ws)
            await ws.send({"type": "websocket.http.response.body", "body": b"no"})
            await try_sends(ws)

        response = self.rejected(app)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.content, b"no")
        self.assertEqual(rejected, ["CONNECTING", "RESPONSE", "DISCONNECTED"])

    def test_chunked_denial_events(self):
        app = self.api.FastAPI()

        @app.websocket("/ws")
        async def deny(ws: self.api.WebSocket):
            await ws.send(
                {
                    "type": "websocket.http.response.start",
                    "status": 429,
                    "headers": [(b"retry-after", b"10")],
                }
            )
            self.assertEqual(ws.application_state.name, "RESPONSE")
            await ws.send(
                {
                    "type": "websocket.http.response.body",
                    "body": b"try ",
                    "more_body": True,
                }
            )
            await ws.send({"type": "websocket.http.response.body", "body": b"later"})

        response = self.rejected(app)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "10")
        self.assertEqual(response.content, b"try later")

    def test_receive_connect_data_and_peer_close(self):
        app = self.api.FastAPI()
        done = threading.Event()
        events = []

        @app.websocket("/ws")
        async def messages(ws: self.api.WebSocket):
            receive = ws.receive_asgi if self.api is bessemer else ws.receive
            events.append(await receive())
            await ws.accept()
            events.append(await receive())
            if self.api is bessemer:
                events.append(await ws.receive(asgi=True))
            else:
                events.append(await receive())
            events.append(await receive())
            with self.assertRaises(RuntimeError):
                await receive()
            done.set()

        with self.client(app) as client, client.websocket_connect("/ws") as session:
            session.send_text("hello")
            session.send_bytes(b"\x00")
            session.close(4100, "finished")
            self.assertTrue(done.wait(3))
        self.assertEqual(
            events,
            [
                {"type": "websocket.connect"},
                {"type": "websocket.receive", "text": "hello"},
                {"type": "websocket.receive", "bytes": b"\x00"},
                {"type": "websocket.disconnect", "code": 4100, "reason": "finished"},
            ],
        )


if find_spec("fastapi") and (find_spec("httpx2") or find_spec("httpx")):
    import fastapi
    import fastapi.testclient
    from starlette.testclient import WebSocketDenialResponse

    class FastAPIDenialTests(WebSocketDenialTests):
        api = fastapi
        client = fastapi.testclient.TestClient
        denial = WebSocketDenialResponse


class NativeHandshakeTests(unittest.TestCase):
    def test_native_raw_and_asgi_reads_can_be_mixed(self):
        app = bessemer.App()

        @app.websocket("/ws")
        async def echo(ws: WebSocket):
            await ws.accept()
            with self.assertRaises(RuntimeError):
                await ws.send_denial_response(bessemer.Response("late", 409))
            first = await ws.receive()
            second = await ws.receive(asgi=True)
            await ws.send_json([first, second])
            await ws.close()

        with TestClient(app) as client, client.websocket_connect("/ws") as session:
            session.send_text("raw")
            session.send_text("event")
            self.assertEqual(
                session.receive_json(),
                ["raw", {"type": "websocket.receive", "text": "event"}],
            )

    def test_denial_headers_and_status_cannot_upgrade_or_control_framing(self):
        app = bessemer.App()

        @app.websocket("/ws")
        async def deny(ws: WebSocket):
            start = {"type": "websocket.http.response.start", "status": 401}
            with self.assertRaises(RuntimeError):
                await ws.send({**start, "status": 101})
            for header in (b"connection", b"upgrade", b"transfer-encoding"):
                with self.assertRaises(RuntimeError):
                    await ws.send({**start, "headers": [(header, b"invalid")]})
            await ws.send({**start, "headers": [(b"content-length", b"10")]})
            with self.assertRaises(RuntimeError):
                await ws.accept()
            await ws.send({"type": "websocket.http.response.body", "body": b"no"})

        with TestClient(app) as client, self.assertRaises(WebSocketDenied) as caught:
            client.websocket_connect("/ws")
        response = caught.exception.response
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.content, b"no")
        self.assertEqual(response.headers["content-length"], "2")

    def test_denial_size_limit_covers_all_body_events(self):
        app = bessemer.App()

        @app.websocket("/ws")
        async def deny(ws: WebSocket):
            await ws.send({"type": "websocket.http.response.start", "status": 401})
            for more in [True, False]:
                try:
                    await ws.send(
                        {
                            "type": "websocket.http.response.body",
                            "body": b"abcdefgh" * 5000,
                            "more_body": more,
                        }
                    )
                except RuntimeError:
                    return

        with (
            TestClient(app, server_options={"max_response_size": 65_536}) as client,
            self.assertRaises(WebSocketDenied) as caught,
        ):
            client.websocket_connect("/ws")
        self.assertEqual(caught.exception.response.status_code, 500)
        self.assertNotIn(b"abcdefgh", caught.exception.response.content)


@unittest.skipUnless(find_spec("starlette"), "requires Starlette")
class DirectASGISocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_receive_and_terminal_state(self):
        events = iter(
            [
                {"type": "websocket.connect"},
                {"type": "websocket.disconnect", "code": 4100, "reason": "done"},
            ]
        )
        sent = []

        async def receive():
            return next(events)

        async def send(event):
            sent.append(event)

        ws = WebSocket({"type": "websocket", "path": "/"}, receive=receive, send=send)
        self.assertEqual(await ws.receive_asgi(), {"type": "websocket.connect"})
        await ws.accept()
        self.assertEqual(
            await ws.receive(),
            {"type": "websocket.disconnect", "code": 4100, "reason": "done"},
        )
        self.assertEqual(ws.client_state, WebSocketState.DISCONNECTED)
        with self.assertRaises(RuntimeError):
            await ws.receive(asgi=True)
        await ws.close()
        self.assertEqual(ws.application_state, WebSocketState.DISCONNECTED)
        with self.assertRaises(RuntimeError):
            await ws.close()
        self.assertEqual(
            [event["type"] for event in sent], ["websocket.accept", "websocket.close"]
        )
