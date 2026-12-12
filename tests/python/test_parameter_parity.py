"""Request model extraction cases checked against FastAPI 0.165.0."""

import unittest
from typing import Annotated

import bessemer
from bessemer.testclient import TestClient

try:
    from pydantic import AliasChoices, BaseModel, ConfigDict, Field, Json
except ImportError:
    BaseModel = None


@unittest.skipIf(BaseModel is None, "requires Pydantic")
class ParameterModelTests(unittest.TestCase):
    api = bessemer
    client = TestClient

    def test_optional_model_applies_extra_policy_without_declared_keys(self):
        class Filters(BaseModel):
            model_config = ConfigDict(extra="forbid")
            limit: int = 10

        class Flexible(Filters):
            model_config = ConfigDict(extra="allow")

        app = self.api.FastAPI()

        @app.get("/strict")
        async def strict(filters: Annotated[Filters | None, self.api.Query()] = None):
            return filters

        @app.get("/cookies")
        async def cookies(filters: Annotated[Filters | None, self.api.Cookie()] = None):
            return filters

        @app.get("/query")
        async def query(filters: Annotated[Flexible | None, self.api.Query()] = None):
            return filters

        @app.post("/form")
        async def form(filters: Annotated[Flexible | None, self.api.Form()] = None):
            return filters

        with self.client(app) as client:
            self.assertIsNone(client.get("/strict").json())
            for source, response in [
                ("query", client.get("/strict?unexpected=1")),
                ("cookie", client.get("/cookies", headers={"cookie": "unexpected=1"})),
            ]:
                with self.subTest(source=source):
                    self.assertEqual(response.status_code, 422)
                    error = response.json()["detail"][0]
                    self.assertEqual(error["type"], "extra_forbidden")
                    self.assertEqual(error["loc"], [source, "unexpected"])
            expected = {"limit": 10, "tag": ["a", "b"], "key": "c"}
            self.assertEqual(client.get("/query?tag=a&tag=b&key=c").json(), expected)
            response = client.post(
                "/form",
                content="tag=a&tag=b&key=c",
                headers={"content-type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(response.json(), expected)

    def test_form_blank_scalars_use_defaults_but_lists_keep_empty_strings(self):
        class Entry(BaseModel):
            name: str
            count: int = 3
            tags: list[str] = Field(default_factory=list)

        app = self.api.FastAPI()

        @app.post("/")
        async def post(entry: Annotated[Entry, self.api.Form()]):
            return entry

        with self.client(app) as client:
            result = client.post("/", data={"name": "Ada", "count": "", "tags": ""})
            self.assertEqual(result.json(), {"name": "Ada", "count": 3, "tags": [""]})
            missing = client.post("/", data={"name": ""})
            self.assertEqual(missing.status_code, 422)
            self.assertEqual(missing.json()["detail"][0]["loc"], ["body", "name"])

    def test_model_aliases_preserve_repeated_values_and_json_fields(self):
        class Search(BaseModel):
            model_config = ConfigDict(populate_by_name=True)
            tags: list[int] = Field(validation_alias=AliasChoices("tag", "filter"))
            groups: list[str] = Field(alias="g")
            ids: Json[list[int]]

        app = self.api.FastAPI()

        @app.get("/")
        async def search(filters: Annotated[Search, self.api.Query()]):
            return filters.model_dump()

        with self.client(app) as client:
            result = client.get("/?filter=1&filter=2&groups=a&groups=b&ids=%5B3,4%5D")
            self.assertEqual(
                result.json(), {"tags": [1, 2], "groups": ["a", "b"], "ids": [3, 4]}
            )
            result = client.get("/?filter=1&tag=2&g=a&ids=%5B%5D")
            self.assertEqual(result.json(), {"tags": [2], "groups": ["a"], "ids": []})

    def test_sequence_branch_in_union_keeps_every_value(self):
        class Search(BaseModel):
            tags: str | list[str]

        app = self.api.FastAPI()

        @app.get("/")
        async def search(filters: Annotated[Search, self.api.Query()]):
            return filters.tags

        with self.client(app) as client:
            self.assertEqual(client.get("/?tags=a").json(), ["a"])
            self.assertEqual(client.get("/?tags=a&tags=b").json(), ["a", "b"])

    def test_headers_respect_aliases_and_configured_error_locations(self):
        class Headers(BaseModel):
            model_config = ConfigDict(loc_by_alias=False, extra="allow")
            x_total: int
            labels: list[str] = Field(validation_alias=AliasChoices("X-Label", "X-Tag"))

        app = self.api.FastAPI()

        @app.get("/")
        async def read(headers: Annotated[Headers, self.api.Header()]):
            return [headers.x_total, headers.labels, headers.model_extra.get("x-extra")]

        with self.client(app) as client:
            values = [
                ("X-Tag", "a"),
                ("x-tag", "b"),
                ("X-Extra", "c"),
                ("X-Extra", "d"),
            ]
            result = client.get(
                "/", headers=[*values, ("X-Total", "2"), ("X-Total", "3")]
            )
            self.assertEqual(result.json(), [2, ["a", "b"], ["c", "d"]])
            error = client.get("/", headers=[*values, ("X-Total", "bad")])
            self.assertEqual(error.json()["detail"][0]["loc"], ["header", "x_total"])
