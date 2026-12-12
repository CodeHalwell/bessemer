"""Compare router and route limit precedence, including the native upload path."""

import unittest
from importlib.util import find_spec
from typing import Annotated

import bessemer
from bessemer.testclient import TestClient
from test_fastapi_reference import reference_installed


class RequestLimits(unittest.TestCase):
    api = bessemer
    client = TestClient

    def test_body_limit_precedence_and_boundary(self):
        api = self.api
        app = api.FastAPI(max_body_size=3)
        router = api.APIRouter(max_body_size=4)
        child = api.APIRouter()

        async def read(item: dict):
            return item

        app.post("/app")(read)
        router.post("/router")(read)
        router.post("/route", max_body_size=6)(read)
        child.post("/include")(read)
        app.include_router(child, max_body_size=5)
        app.include_router(router, max_body_size=5)
        with self.client(app) as client:
            for path, size in (
                ("/app", 3),
                ("/router", 4),
                ("/include", 5),
                ("/route", 6),
            ):
                for extra, status in ((0, 200), (1, 413)):
                    with self.subTest(path=path, extra=extra):
                        result = client.post(
                            path,
                            content=b"{}" + b" " * (size - 2 + extra),
                            headers={"content-type": "application/json"},
                        )
                        self.assertEqual(result.status_code, status)

    def test_fields_and_files_merge_independently(self):
        api = self.api
        app = api.FastAPI(
            form_limits={"max_fields": 0, "max_files": 0, "max_part_size": 0}
        )
        router = api.APIRouter(form_limits={"max_fields": 1})

        @router.post("/", form_limits={"max_part_size": 3})
        async def upload(a: str = api.Form(), f: api.UploadFile | None = None):
            return a

        app.include_router(router, form_limits={"max_files": 1})
        with self.client(app) as client:
            one = {"f": ("n", b"more than 3")}
            for data, files, status in (
                ({"a": "12"}, None, 200),
                ({"a": "123"}, None, 400),
                ({"a": "1", "b": "2"}, None, 400),
                ({"a": "123"}, one, 200),
                ({"a": "1234"}, one, 400),
                ({"a": "1"}, one | {"other": ("m", b"")}, 400),
            ):
                with self.subTest(data=data, files=files):
                    self.assertEqual(
                        client.post("/", data=data, files=files).status_code, status
                    )

    def test_empty_body_limit_and_invalid_configuration(self):
        api = self.api
        for value in (True, -1, 2.5, "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                api.FastAPI(max_body_size=value)
            with self.assertRaises(ValueError):
                api.APIRouter(form_limits={"max_files": value})
        with self.assertRaises(ValueError):
            api.FastAPI(form_limits={"max_parts": 10})
        app = api.FastAPI(max_body_size=0)

        @app.post("/")
        async def empty(req: api.Request):
            return len(await req.body())

        with self.client(app) as client:
            self.assertEqual(client.post("/").json(), 0)
            self.assertEqual(client.post("/", content=b"x").status_code, 413)

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_model_form_limit(self):
        from pydantic import BaseModel

        class Login(BaseModel):
            user: str

        api = self.api
        app = api.FastAPI(form_limits={"max_fields": 1})

        @app.post("/")
        async def login(form: Annotated[Login, api.Form()]):
            return form.user

        with self.client(app) as client:
            self.assertEqual(client.post("/", data={"user": "one"}).json(), "one")
            self.assertEqual(
                client.post("/", data={"user": "one", "extra": "two"}).status_code, 400
            )


class NativeLimits(unittest.TestCase):
    def test_disk_spooling_respects_route_limits_and_releases_capacity(self):
        app = bessemer.App()

        @app.post(
            "/",
            max_body_size=4096,
            form_limits={"max_fields": 1, "max_files": 1, "max_part_size": 2},
        )
        async def upload(f: bessemer.UploadFile, n: str = bessemer.Form()):
            return f.size

        options = {"max_body_size": 256, "max_upload_size": 8192}
        with TestClient(app, server_options=options) as client:
            one = {"f": ("n", b"f" * 1024)}
            for data, files, status in (
                ({"n": "x"}, {"f": ("n", b"f" * 4096)}, 413),
                ({"n": "xx", "b": "y"}, one, 400),
                ({"n": "xxx"}, one, 400),
                ({"n": "xx"}, one | {"extra": ("extra", b"")}, 400),
                ({"n": "xx"}, one, 200),
            ):
                response = client.post("/", data=data, files=files)
                self.assertEqual(response.status_code, status, response.text)

    def test_chunked_spooling_enforces_limits_during_reads(self):
        from http.client import HTTPConnection

        app = bessemer.App()

        @app.post("/", max_body_size=2048, form_limits={"max_fields": 1})
        async def upload(f: bessemer.UploadFile, n: str = bessemer.Form()):
            return f.size

        field = b'--b\r\nContent-Disposition: form-data; name="n"\r\n\r\nx\r\n'
        file = b'--b\r\nContent-Disposition: form-data; name="f"; filename="a"\r\n\r\n'
        options = {"max_body_size": 256, "max_upload_size": 8192}
        with TestClient(app, server_options=options) as client:
            for fields, size, status in (
                (1, 2048, 413),
                (2, 1024, 400),
                (1, 1024, 200),
            ):
                connection = HTTPConnection("127.0.0.1", client._port, timeout=3)
                self.addCleanup(connection.close)
                body = iter([field * fields, file, b"x" * size, b"\r\n--b--\r\n"])
                connection.request(
                    "POST",
                    "/",
                    body,
                    {"Content-Type": "multipart/form-data; boundary=b"},
                    encode_chunked=True,
                )
                response = connection.getresponse()
                data = response.read()
                self.assertEqual(response.status, status, data)
                if status == 200:
                    self.assertEqual(data, b"1024")

    def test_server_ceiling_cannot_be_raised_by_route(self):
        app = bessemer.App(max_body_size=128)

        @app.post("/", max_body_size=1024)
        async def echo(item: dict):
            return item

        with TestClient(app, server_options={"max_body_size": 64}) as client:
            self.assertEqual(client.post("/", json={"data": "x" * 66}).status_code, 413)


if reference_installed:
    import fastapi
    from fastapi.testclient import TestClient as ReferenceClient

    class FastAPILimits(RequestLimits):
        api = fastapi
        client = ReferenceClient
