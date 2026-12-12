"""Binding regressions shared by native Bessemer, hosted ASGI and FastAPI."""

import unittest
from importlib.util import find_spec
from typing import Annotated

import bessemer
from bessemer.testclient import TestClient
from test_fastapi_reference import reference_installed


@unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
class MigrationInputs(unittest.TestCase):
    api = bessemer
    client = TestClient

    @unittest.skipUnless(find_spec("email_validator"), "requires email-validator")
    def test_email_query_validates_missing_and_malformed_values(self):
        from pydantic import EmailStr

        app = self.api.FastAPI()

        @app.post("/contact")
        def contact(email_to: EmailStr):
            return email_to

        schema = app.openapi()["paths"]["/contact"]["post"]["parameters"][0]
        self.assertEqual(schema["schema"]["format"], "email")
        self.assertEqual(schema["in"], "query")
        with self.client(app) as client:
            response = client.post("/contact?email_to=user@EXAMPLE.ORG")
            self.assertEqual(response.json(), "user@example.org")
            for query, error in [("", "missing"), ("?email_to=invalid", "value_error")]:
                response = client.post("/contact" + query)
                self.assertEqual(response.status_code, 422)
                detail = response.json()["detail"][0]
                self.assertEqual(detail["loc"], ["query", "email_to"])
                self.assertEqual(detail["type"], error)

    def test_url_and_ip_types_are_validated_as_scalars(self):
        from pydantic import HttpUrl, IPvAnyAddress

        app = self.api.FastAPI()

        @app.get("/")
        async def read(url: HttpUrl, address: IPvAnyAddress):
            return [str(url), str(address)]

        with self.client(app) as client:
            result = client.get("/?url=https://EXAMPLE.ORG&address=::1")
            self.assertEqual(result.json(), ["https://example.org/", "::1"])
            self.assertEqual(client.get("/?url=bad&address=::1").status_code, 422)
            self.assertEqual(
                client.get("/?url=https://example.org&address=bad").status_code, 422
            )

    def test_nullable_query_and_model_union(self):
        from pydantic import BaseModel

        class A(BaseModel):
            a: int

        class B(BaseModel):
            b: str

        app = self.api.FastAPI()

        @app.post("/")
        async def read(x: int | str | None = None, item: A | B | None = None):
            return [x, None if item is None else item.model_dump()]

        with self.client(app) as client:
            self.assertEqual(client.post("/").json(), [None, None])
            result = client.post(
                "/?x=hello",
                content=b"null",
                headers={"content-type": "application/json"},
            )
            self.assertEqual(result.json(), ["hello", None])
            for body in ({"a": 7}, {"b": "example"}):
                self.assertEqual(client.post("/?x=42", json=body).json(), ["42", body])
            self.assertEqual(client.post("/", json={"c": 8}).status_code, 422)

    def test_repeated_form_order_and_error_locations(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def submit(
            values: Annotated[list[int], api.Form(alias="data", min_length=2)],
            tags: Annotated[list[str] | None, api.Form()] = None,
        ):
            return [values, tags]

        with self.client(app) as client:
            for files in (None, {"upload": ("note.txt", b"hello")}):
                with self.subTest(multipart=bool(files)):
                    data = {"data": ["3", "1", "3"], "tags": ["b", "", "a"]}
                    response = client.post("/", data=data, files=files)
                    self.assertEqual(response.json(), [[3, 1, 3], ["b", "", "a"]])
                    result = client.post("/", data={"data": ["1", "2"]}, files=files)
                    self.assertEqual(result.json(), [[1, 2], None])
                    for data, suffix, error in (
                        ({"data": ["1", "bad"]}, [1], "int_parsing"),
                        ({"data": ["1"]}, [], "too_short"),
                        ({"tags": "ok"}, [], "missing"),
                    ):
                        response = client.post("/", data=data, files=files)
                        self.assertEqual(response.status_code, 422)
                        detail = response.json()["detail"][0]
                        self.assertEqual(detail["loc"], ["body", "data", *suffix])
                        self.assertEqual(detail["type"], error)


@unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
class FormLimits(unittest.TestCase):
    client = TestClient

    def test_each_occurrence_counts_towards_limits(self):
        app = bessemer.App(form_limits={"max_fields": 2, "max_part_size": 6})

        @app.post("/")
        async def submit(data: Annotated[list[str], bessemer.Form()]):
            return data

        with self.client(app) as client:
            for files in (None, {"upload": ("note.txt", b"hello")}):
                for values in (["1", "2", "3"], ["oversize", "ok"]):
                    response = client.post("/", data={"data": values}, files=files)
                    self.assertEqual(response.status_code, 400)


@unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
class NativeRepeatedForms(unittest.TestCase):
    def test_spooled_upload_preserves_repeated_fields_and_scalar_last_value(self):
        app = bessemer.App(form_limits={"max_fields": 3})

        @app.post("/")
        async def submit(
            file: bessemer.UploadFile,
            tags: Annotated[list[str], bessemer.Form()],
            last: Annotated[str, bessemer.Form(alias="tags")],
        ):
            return [tags, last, file.size]

        options = {"max_body_size": 256, "max_upload_size": 8192}
        files = {"file": ("note.txt", b"x" * 1024)}
        with TestClient(app, server_options=options) as client:
            tags = ["first", "second", "last"]
            response = client.post("/", data={"tags": tags}, files=files)
            self.assertEqual(response.json(), [tags, "last", 1024])
            response = client.post("/", data={"tags": [*tags, "extra"]}, files=files)
            self.assertEqual(response.status_code, 400)


if reference_installed:
    import fastapi
    import fastapi.testclient
    import starlette.testclient

    class ReferenceInputs(MigrationInputs):
        api = fastapi
        client = fastapi.testclient.TestClient

    class HostedInputs(MigrationInputs):
        client = starlette.testclient.TestClient

    class HostedFormLimits(FormLimits):
        client = starlette.testclient.TestClient
