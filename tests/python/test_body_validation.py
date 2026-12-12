"""JSON values and missing bodies must keep their distinct validation paths."""
# ruff: noqa: B008 -- Exercise the public marker-as-default API.

import importlib.util
import unittest
from typing import Annotated

from bessemer import App, Body
from bessemer.testclient import TestClient

NATIVE = importlib.util.find_spec("bessemer._native") is not None
PYDANTIC = importlib.util.find_spec("pydantic") is not None


@unittest.skipUnless(NATIVE, "needs the native extension")
class BodyValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = App()

        @app.post("/number")
        async def number(x: float = Body()):
            return x

        @app.post("/factory")
        async def factory(x: int | None = Body(default_factory=lambda: 123)):
            return x

        @app.post("/nonnullable")
        async def nonnullable(x: int = Body(default_factory=lambda: 123)):
            return x

        if PYDANTIC:
            from pydantic import (
                AfterValidator,
                BaseModel,
                BeforeValidator,
                PlainValidator,
                WrapValidator,
            )

            incremented = Annotated[int, AfterValidator(lambda value: value + 1)]
            maybe_number = Annotated[
                int | None,
                BeforeValidator(lambda value: None if value == "missing" else value),
            ]
            cls.incremented = incremented
            cls.maybe_number = maybe_number

            @app.post("/inner")
            async def inner(x: incremented | None = Body(None)):
                return x

            @app.post("/outer")
            async def outer(x: maybe_number = Body(None)):
                return x

            def flatten(rows):
                if not isinstance(rows, list):
                    return rows
                return [item for row in rows for item in row]

            @app.post("/limited")
            async def limited(
                x: Annotated[list, Body(max_length=1), BeforeValidator(flatten)],
            ):
                return x

            @app.post("/limited-plain")
            async def limited_plain(
                x: Annotated[
                    list | None,
                    Body(max_length=1),
                    PlainValidator(lambda value: [1, 2] if value is None else value),
                ],
            ):
                return x

            @app.post("/limited-wrap")
            async def limited_wrap(
                x: Annotated[
                    list,
                    Body(max_length=1),
                    WrapValidator(lambda value, handler: [*handler(value), 1]),
                ],
            ):
                return x

            class Payload(BaseModel):
                number: int

            @app.post("/limited-model")
            async def limited_model(
                x: Annotated[
                    Payload, Body(max_length=1), PlainValidator(Payload.model_validate)
                ],
            ):
                return x

            @app.post("/reject-null")
            async def reject_null(
                x: Annotated[
                    int | None, Body(), PlainValidator(lambda value: int(value))
                ],
            ):
                return x

        cls.client = cls.enterClassContext(TestClient(app))

    def post(self, path, body):
        return self.client.post(
            path, content=body, headers={"Content-Type": "application/json"}
        )

    @unittest.skipUnless(PYDANTIC, "needs Pydantic")
    def test_inner_validator_skips_null(self):
        from pydantic import TypeAdapter

        expected = TypeAdapter(self.incremented | None).validate_python(None)
        self.assertEqual(self.post("/inner", b"2").json(), 3)
        response = self.post("/inner", b"null")
        self.assertEqual((response.status_code, response.json()), (200, expected))

    @unittest.skipUnless(PYDANTIC, "needs Pydantic")
    def test_outer_validator_can_produce_null(self):
        from pydantic import TypeAdapter

        expected = TypeAdapter(self.maybe_number).validate_python("missing")
        response = self.post("/outer", b'"missing"')
        self.assertEqual((response.status_code, response.json()), (200, expected))

    def test_out_of_range_float_is_a_validation_error(self):
        response = self.post("/number", str(10**400).encode())
        self.assertEqual(response.status_code, 422)

    def test_factory_only_supplies_absent_body(self):
        self.assertEqual(self.post("/factory", b"").json(), 123)
        response = self.post("/factory", b"null")
        self.assertEqual((response.status_code, response.json()), (200, None))
        self.assertEqual(self.post("/nonnullable", b"").json(), 123)
        self.assertEqual(self.post("/nonnullable", b"null").status_code, 422)

    @unittest.skipUnless(PYDANTIC, "needs Pydantic")
    def test_max_length_is_checked_after_before_validator(self):
        self.assertEqual(self.post("/limited", b"[[1]]").json(), [1])
        self.assertEqual(self.post("/limited", b"[[1,2]]").status_code, 422)
        self.assertEqual(self.post("/limited", b"2").status_code, 422)

    @unittest.skipUnless(PYDANTIC, "needs Pydantic")
    def test_body_limits_apply_when_a_validator_replaces_validation(self):
        for route, accepted, rejected in (
            ("/limited-plain", b"[1]", (b"[1,2]", b"null")),
            ("/limited-wrap", b"[]", (b"[1]",)),
            ("/limited-model", b'{"number":1}', (b'{"number":1,"extra":2}',)),
        ):
            with self.subTest(route=route):
                self.assertEqual(self.post(route, accepted).status_code, 200)
                for value in rejected:
                    with self.subTest(value=value):
                        self.assertEqual(self.post(route, value).status_code, 422)

    @unittest.skipUnless(PYDANTIC, "needs Pydantic")
    def test_explicit_null_and_non_null_report_the_same_type_error(self):
        null = self.post("/reject-null", b"null")
        non_null = self.post("/reject-null", b"{}")
        self.assertEqual((null.status_code, non_null.status_code), (422, 422))
        self.assertEqual(null.json(), non_null.json())
