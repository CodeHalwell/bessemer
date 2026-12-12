"""ASGI connection, CORS and compression contracts."""

import asyncio
import gzip
import unittest

import bessemer
from bessemer.middleware import CORSMiddleware, GZipMiddleware
from bessemer.requests import HTTPConnection
from bessemer.testclient import TestClient
from test_fastapi_reference import reference_installed


def scope():
    return {
        "type": "http",
        "path": "/v1/items",
        "root_path": "/v1",
        "method": "POST",
        "scheme": "https",
        "headers": [
            (b"host", b"example.test"),
            (b"accept", b"text/plain"),
            (b"authorization", b"private"),
        ],
        "client": ("127.0.0.1", 9012),
        "query_string": b"a=2",
        "extensions": {"http.response.push": {}},
    }


class Transport(unittest.TestCase):
    api = bessemer
    client = TestClient
    cors = CORSMiddleware
    connection = HTTPConnection

    def test_connection_scope_and_state(self):
        data = scope()
        connection = self.connection(data)
        self.assertEqual(connection.query_params["a"], "2")
        self.assertEqual(connection.client.port, 9012)
        self.assertEqual(str(connection.url), "https://example.test/v1/items?a=2")
        self.assertEqual(str(connection.base_url), "https://example.test/v1/")
        connection.state.flag = True
        self.assertIs(data["state"]["flag"], True)

    def test_request_chunks_and_push_headers(self):
        messages = iter(
            [
                {"type": "http.request", "body": b'{"a":', "more_body": True},
                {"type": "http.request", "body": b"2}"},
            ]
        )
        sent = []

        async def receive():
            return next(messages)

        async def send(message):
            sent.append(message)

        async def check():
            request = self.api.Request(scope=scope(), receive=receive, send=send)
            self.assertEqual(await request.json(), {"a": 2})
            self.assertEqual(await request.body(), b'{"a":2}')
            await request.send_push_promise("/x")
            self.assertEqual(
                sent,
                [
                    {
                        "type": "http.response.push",
                        "path": "/x",
                        "headers": [(b"accept", b"text/plain")],
                    }
                ],
            )

        asyncio.run(check())

    def test_cors_full_match_and_private_network_preflight(self):
        for enabled in (False, True):
            app = self.api.FastAPI()
            app.add_middleware(
                self.cors,
                allow_origin_regex=r"https://[a-z]+\.example\.test",
                allow_private_network=enabled,
            )

            @app.get("/")
            async def ok():
                return {"ok": True}

            with self.client(app) as c:
                origin = "https://shop.example.test"
                r = c.get("/", headers={"Origin": origin})
                self.assertEqual(r.headers.get("access-control-allow-origin"), origin)
                bad = c.get("/", headers={"Origin": origin + ".other"})
                self.assertIsNone(bad.headers.get("access-control-allow-origin"))
                response = c.options(
                    "/",
                    headers={
                        "origin": origin,
                        "access-control-request-method": "GET",
                        "access-control-request-private-network": "true",
                    },
                )
                self.assertEqual(response.status_code // 100, 2 if enabled else 4)
                self.assertEqual(
                    response.headers.get("access-control-allow-private-network"),
                    "true" if enabled else None,
                )


class NativeTransport(unittest.TestCase):
    def test_compression_level_controls_gzip_bytes(self):
        lengths = []
        for level in (1, 9):
            app = bessemer.App()
            app.add_middleware(GZipMiddleware, minimum_size=1, compresslevel=level)

            @app.get("/")
            def read():
                return bessemer.PlainTextResponse("abc" * 3000)

            with TestClient(app) as client:
                response = client.get("/", headers={"accept-encoding": "gzip"})
                self.assertEqual(gzip.decompress(response.content), b"abc" * 3000)
                lengths.append(len(response.content))
        self.assertLess(lengths[1], lengths[0])
        with self.assertRaises(ValueError):
            bessemer.App().add_middleware(GZipMiddleware, compresslevel=10)


if reference_installed:
    import fastapi
    from fastapi.middleware.cors import CORSMiddleware as ReferenceCors
    from fastapi.requests import HTTPConnection as ReferenceConnection
    from fastapi.testclient import TestClient as ReferenceClient

    class FastAPITransport(Transport):
        api = fastapi
        cors = ReferenceCors
        connection = ReferenceConnection
        client = ReferenceClient
