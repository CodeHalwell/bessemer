"""Pydantic validation options on Bessemer and FastAPI 0.165.0."""

import math
import unittest
from decimal import Decimal
from importlib.util import find_spec
from typing import Annotated

import bessemer
from bessemer.testclient import TestClient


@unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
class ValidationOptionsTests(unittest.TestCase):
    api = bessemer
    client = TestClient

    def test_decimal_precision_alias_priority_and_schema(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/")
        async def price(
            amount: Annotated[
                Decimal,
                api.Query(
                    alias="value", alias_priority=5, max_digits=5, decimal_places=2
                ),
            ],
        ):
            return str(amount)

        parameter = app.openapi()["paths"]["/"]["get"]["parameters"][0]
        self.assertEqual(parameter["name"], "value")
        with self.client(app) as client:
            self.assertEqual(client.get("/?value=123.45").json(), "123.45")
            for value, code in [
                ("12.345", "decimal_max_places"),
                ("1234.56", "decimal_max_digits"),
            ]:
                error = client.get("/?value=" + value).json()["detail"][0]
                self.assertEqual(error["loc"], ["query", "value"])
                self.assertEqual(error["type"], code)

    def test_nonfinite_query_values_are_opt_in(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/")
        async def finite(
            allow: Annotated[float, api.Query(allow_inf_nan=True)],
            deny: Annotated[float, api.Query(allow_inf_nan=False)],
        ):
            return [math.isfinite(allow), math.isfinite(deny)]

        with self.client(app) as client:
            for value in ["inf", "-inf", "nan"]:
                self.assertEqual(
                    client.get(f"/?allow={value}&deny=2").json(), [False, True]
                )
                self.assertEqual(client.get(f"/?allow=1&deny={value}").status_code, 422)

    def test_union_mode_for_query_and_json(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def choose(
            first: Annotated[int | str, api.Query(union_mode="left_to_right")],
            smart: Annotated[int | str, api.Query(union_mode="smart")],
            body: Annotated[int | str, api.Body(union_mode="left_to_right")],
        ):
            return [first, smart, body]

        with self.client(app) as client:
            self.assertEqual(
                client.post("/?first=1&smart=2", json="3").json(), [1, "2", 3]
            )

    def test_sequence_and_body_fail_fast(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/first")
        async def first(
            tags: Annotated[list[int], api.Query(fail_fast=True)],
            values: Annotated[list[int], api.Body(fail_fast=True)],
        ):
            return [tags, values]

        @app.post("/all")
        async def all_errors(values: Annotated[list[int], api.Body(fail_fast=False)]):
            return values

        with self.client(app) as client:
            for path, body, expected in [
                ("/first?tags=a&tags=b", [1], [["query", "tags", 0]]),
                ("/first?tags=1", ["a", "b"], [["body", 0]]),
                ("/all", ["a", "b"], [["body", 0], ["body", 1]]),
            ]:
                response = client.post(path, json=body)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(
                    [item["loc"] for item in response.json()["detail"]], expected
                )

    def test_nested_typed_body_keeps_error_locations(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def rows(
            payload: Annotated[list[dict[str, list[int]]], api.Body(fail_fast=True)],
        ):
            return payload

        with self.client(app) as client:
            self.assertEqual(
                client.post("/", json=[{"scores": ["3"]}]).json(), [{"scores": [3]}]
            )
            response = client.post("/", json=[{"scores": ["a"]}, {"scores": ["b"]}])
            self.assertEqual(response.status_code, 422)
            self.assertEqual(
                [error["loc"] for error in response.json()["detail"]],
                [["body", 0, "scores", 0]],
            )

    def test_validate_defaults_on_missing_inputs_only(self):
        api = self.api
        app = api.FastAPI()
        calls = []

        def factory():
            calls.append(1)
            return ["4"]

        @app.post("/")
        async def read(
            tags: Annotated[
                list[int], api.Query(default_factory=factory, validate_default=True)
            ],
            parsed: Annotated[int, api.Query(validate_default=True)] = "1",
            raw: Annotated[int, api.Query(validate_default=False)] = "2",
            body: Annotated[int, api.Body(validate_default=True)] = "3",
        ):
            return [parsed, raw, body, tags]

        with self.client(app) as client:
            self.assertEqual(client.post("/").json(), [1, "2", 3, [4]])
            self.assertEqual(
                client.post("/?tags=5&raw=6", json=7).json(), [1, 6, 7, [5]]
            )
        self.assertEqual(calls, [1])

    def test_invalid_default_is_validated_only_when_omitted(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/")
        async def get(
            limit: Annotated[int, api.Query(ge=1, validate_default=True)] = 0,
        ):
            return limit

        with self.client(app) as client:
            self.assertEqual(client.get("/").status_code, 422)
            self.assertEqual(client.get("/?limit=3").json(), 3)

    def test_embedded_body_options(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def read(
            price: Annotated[Decimal, api.Body(max_digits=4, decimal_places=2)],
            value: Annotated[int | str, api.Body(union_mode="left_to_right")],
        ):
            return [str(price), value]

        with self.client(app) as client:
            self.assertEqual(
                client.post("/", json={"price": "2.31", "value": "5"}).json(),
                ["2.31", 5],
            )
            self.assertEqual(
                client.post("/", json={"price": "2.123", "value": 5}).status_code, 422
            )


if find_spec("fastapi") and (find_spec("httpx2") or find_spec("httpx")):
    import fastapi
    import fastapi.testclient

    class FastAPIValidationOptionsTests(ValidationOptionsTests):
        api = fastapi
        client = fastapi.testclient.TestClient


class MarkerDeclarationTests(unittest.TestCase):
    def test_invalid_marker_options(self):
        for options in (
            {"max_digits": True},
            {"decimal_places": -1},
            {"fail_fast": 1},
            {"validate_default": "false"},
            {"alias_priority": 1.5},
            {"allow_inf_nan": 2},
            {"union_mode": "invalid"},
        ):
            with (
                self.subTest(options=options),
                self.assertRaises((TypeError, ValueError)),
            ):
                bessemer.Query(**options)

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_invalid_option_targets_fail_at_build(self):
        for options in [
            {"max_digits": 3},
            {"decimal_places": 1},
            {"allow_inf_nan": True},
            {"fail_fast": True},
            {"union_mode": "smart"},
        ]:
            with self.subTest(options=options):
                app = bessemer.App()
                marker = bessemer.Query(**options)

                @app.get("/")
                async def bad(x: Annotated[str, marker]):
                    return x

                with self.assertRaises(ValueError):
                    app.build()

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_pydantic_fields_preserve_metadata(self):
        from pydantic import Field

        app = bessemer.App()

        @app.get("/")
        async def read(
            amount: Annotated[
                Decimal,
                Field(alias="cost", alias_priority=3, decimal_places=1, max_digits=4),
            ],
            first: Annotated[int | str, Field(union_mode="left_to_right")],
            seq: Annotated[int, Field(validate_default=True)] = "1",
        ):
            return [str(amount), first, seq]

        with TestClient(app) as client:
            self.assertEqual(client.get("/?cost=2.1&first=3").json(), ["2.1", 3, 1])
            self.assertEqual(client.get("/?cost=2.15&first=3").status_code, 422)
