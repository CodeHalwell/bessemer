"""WebSocket input contracts run against both real handshakes and FastAPI."""

import unittest
from importlib.util import find_spec
from typing import Annotated
from uuid import UUID

import bessemer
from bessemer.exceptions import WebSocketRequestValidationError
from bessemer.requests import HTTPConnection
from bessemer.security import SecurityScopes
from bessemer.testclient import TestClient


class WebSocketInputTests(unittest.TestCase):
    api = bessemer
    client = TestClient
    connection = HTTPConnection
    scopes = SecurityScopes
    validation_error = WebSocketRequestValidationError
    disconnect = bessemer.WebSocketDisconnect

    def test_path_query_header_cookie_and_omitted_values(self):
        api = self.api
        app = api.FastAPI()

        @app.websocket("/rooms/{room}")
        async def chat(
            socket: api.WebSocket,
            room: Annotated[int, api.Path(gt=0)],
            x_rate: Annotated[float, api.Header()],
            session: Annotated[int | None, api.Cookie(alias="sid")] = None,
            active: Annotated[bool, api.Query(alias="live")] = False,
            limit: int = 3,
        ):
            await socket.accept()
            await socket.send_json([room, x_rate, session, active, limit])
            await socket.close()

        with self.client(app, headers={"x-rate": "1.5"}) as client:
            with client.websocket_connect("/rooms/11") as socket:
                self.assertEqual(socket.receive_json(), [11, 1.5, None, False, 3])
            client.cookies.set("sid", "71")
            with client.websocket_connect(
                "/rooms/12?live=yes&limit=4&limit=5"
            ) as socket:
                self.assertEqual(socket.receive_json(), [12, 1.5, 71, True, 5])

    def test_shared_dependency_connection_and_security_scopes(self):
        api = self.api
        app = api.FastAPI()
        calls = []

        async def session(
            connection: self.connection,
            scopes: self.scopes,
            room: UUID,
            ticket: Annotated[int, api.Query(alias="t")],
            user: Annotated[str, api.Header(alias="X-User")],
        ):
            calls.append(ticket)
            return [connection.scope["type"], scopes.scopes, room.hex, ticket, user]

        access = api.Security(session, scopes=["read"])

        @app.get("/http/{room}")
        async def read(info=access):
            return info

        @app.websocket("/ws/{room}", dependencies=[access])
        async def listen(socket: api.WebSocket, info=access):
            await socket.accept()
            await socket.send_json(info)
            await socket.close()

        room = "9f5d0b90e426408f9422e6158ba26961"
        with self.client(app, headers={"x-user": "Ada"}) as client:
            response = client.get(f"/http/{room}?t=1")
            self.assertEqual(response.json(), ["http", ["read"], room, 1, "Ada"])
            with client.websocket_connect(f"/ws/{room}?t=2") as socket:
                self.assertEqual(
                    socket.receive_json(), ["websocket", ["read"], room, 2, "Ada"]
                )
        self.assertEqual(calls, [1, 2])

    def test_invalid_handshakes_do_not_run_the_endpoint(self):
        api = self.api
        app = api.FastAPI()
        called = []

        @app.websocket("/rooms/{room}")
        async def chat(
            socket: api.WebSocket, room: int, limit: Annotated[int, api.Query(ge=1)]
        ):
            called.append(room)
            await socket.accept()
            await socket.close()

        with self.client(app) as client:
            for target in ["/rooms/oops?limit=1", "/rooms/3", "/rooms/3?limit=0"]:
                with (
                    self.subTest(target=target),
                    self.assertRaises(self.disconnect) as caught,
                    client.websocket_connect(target),
                ):
                    self.fail("unexpected upgrade")
                self.assertEqual(caught.exception.code, 1008)
        self.assertEqual(called, [])

    @unittest.skipUnless(find_spec("pydantic_core"), "requires Pydantic error codes")
    def test_validation_handler_gets_input_locations_and_types(self):
        api = self.api
        app = api.FastAPI()

        @app.exception_handler(self.validation_error)
        async def invalid(socket, error):
            await socket.accept()
            await socket.send_json(
                [[item["loc"], item["type"]] for item in error.errors()]
            )
            await socket.close()

        @app.websocket("/rooms/{room}")
        async def chat(
            socket: api.WebSocket,
            room: int,
            page: Annotated[int, api.Query(alias="p", ge=1)],
            x_active: Annotated[bool, api.Header()],
            session: Annotated[str, api.Cookie(alias="sid")],
        ):
            self.fail("validation did not run")

        with (
            self.client(app) as client,
            client.websocket_connect(
                "/rooms/bad?p=0", headers={"x-active": "oops"}
            ) as socket,
        ):
            self.assertEqual(
                socket.receive_json(),
                [
                    [["path", "room"], "int_parsing"],
                    [["query", "p"], "greater_than_equal"],
                    [["header", "x-active"], "bool_parsing"],
                    [["cookie", "sid"], "missing"],
                ],
            )

    def test_invalid_dependency_skips_its_call_and_collects_sibling_errors(self):
        api = self.api
        app = api.FastAPI()
        called = []

        async def first(one: int):
            called.append("first")

        child_dependency = api.Depends(first)

        async def parent(two: int, child=child_dependency):
            called.append("parent")

        async def sibling():
            called.append("sibling")

        async def last(three: int):
            called.append("last")

        @app.exception_handler(self.validation_error)
        async def invalid(ws, error):
            await ws.accept()
            await ws.send_json([entry["loc"] for entry in error.errors()])
            await ws.close()

        last_dependency = api.Depends(last)

        @app.websocket("/ws", dependencies=[api.Depends(parent), api.Depends(sibling)])
        async def listen(ws: api.WebSocket, four: int, dep=last_dependency):
            called.append("handler")

        with self.client(app) as client, client.websocket_connect("/ws") as ws:
            self.assertEqual(
                ws.receive_json(),
                [["query", name] for name in ("one", "two", "three", "four")],
            )
        self.assertEqual(called, ["sibling"])

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_query_model_validation_waits_for_declared_dependencies(self):
        from pydantic import BaseModel, model_validator

        api = self.api
        app = api.FastAPI()
        events = []

        class Filters(BaseModel):
            count: int

            @model_validator(mode="after")
            def checked(self):
                events.append("validate")
                return self

        async def gate():
            events.append("gate")

        access = api.Depends(gate)

        @app.websocket("/ws")
        async def listen(
            ws: api.WebSocket, filters: Annotated[Filters, api.Query()], token=access
        ):
            await ws.accept()
            await ws.send_json([filters.count, events])
            await ws.close()

        with self.client(app) as client, client.websocket_connect("/ws?count=2") as ws:
            self.assertEqual(ws.receive_json(), [2, ["gate", "validate"]])

    def test_validation_unwinds_resources_before_error_handler(self):
        api = self.api
        app = api.FastAPI()
        events = []

        async def resource():
            events.append("enter")
            try:
                yield
            except self.validation_error:
                events.append("rollback")
                raise

        @app.exception_handler(self.validation_error)
        async def invalid(socket, error):
            await socket.accept()
            await socket.send_json(events)
            await socket.close()

        @app.websocket("/ws", dependencies=[api.Depends(resource)])
        async def listen(socket: api.WebSocket, required: int):
            self.fail("missing required input")

        with self.client(app) as client, client.websocket_connect("/ws") as socket:
            self.assertEqual(socket.receive_json(), ["enter", "rollback"])

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_model_and_sequence_validation_in_dependency(self):
        from pydantic import BaseModel, Field

        api = self.api
        app = api.FastAPI()

        class Filter(BaseModel):
            count: int = Field(gt=0)

        async def select(filters: Annotated[Filter, api.Query()]):
            return filters.count

        dependency = api.Depends(select)

        @app.websocket("/ws")
        async def listen(
            socket: api.WebSocket,
            tags: Annotated[list[int], api.Query(alias="tag")],
            count=dependency,
        ):
            await socket.accept()
            await socket.send_json([tags, count])
            await socket.close()

        with self.client(app) as client:
            with client.websocket_connect("/ws?count=2&tag=1&tag=3") as socket:
                self.assertEqual(socket.receive_json(), [[1, 3], 2])
            for target in ["/ws?count=0&tag=1", "/ws?count=2&tag=bad"]:
                with (
                    self.subTest(target=target),
                    self.assertRaises(self.disconnect) as caught,
                    client.websocket_connect(target),
                ):
                    self.fail("unexpected upgrade")
                self.assertEqual(caught.exception.code, 1008)


class WebSocketDeclarations(unittest.TestCase):
    def test_handshake_cannot_bind_a_body_even_in_a_dependency(self):
        for annotation, marker in [
            (str, bessemer.Body()),
            (str, bessemer.Form()),
            (bytes, bessemer.File()),
            (dict, None),
        ]:
            with self.subTest(marker=marker):
                app = bessemer.App()
                field = Annotated[annotation, marker] if marker else annotation

                async def read(value: field):
                    return value

                @app.websocket("/ws", dependencies=[bessemer.Depends(read)])
                async def listen(socket: bessemer.WebSocket):
                    pass

                with self.assertRaisesRegex(ValueError, "WebSocket routes cannot bind"):
                    app.build()


if find_spec("fastapi") and (find_spec("httpx2") or find_spec("httpx")):
    import fastapi
    import fastapi.exceptions
    import fastapi.requests
    import fastapi.security
    import fastapi.testclient

    class FastAPIWebSocketTests(WebSocketInputTests):
        api = fastapi
        client = fastapi.testclient.TestClient
        connection = fastapi.requests.HTTPConnection
        scopes = fastapi.security.SecurityScopes
        validation_error = fastapi.exceptions.WebSocketRequestValidationError
        disconnect = fastapi.WebSocketDisconnect
