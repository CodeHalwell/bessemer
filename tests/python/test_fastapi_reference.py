"""Run identical application code and assertions against both installed frameworks."""

# ruff: noqa: B008 -- Exercise the dependency and query marker defaults of both APIs.

import asyncio
import inspect
import os
import unittest
from importlib.util import find_spec

import bessemer
from bessemer import datastructures
from bessemer.background import BackgroundTask
from bessemer.requests import HTTPConnection
from bessemer.security import SecurityScopes
from bessemer.testclient import TestClient

reference_installed = (
    find_spec("fastapi")
    and find_spec("python_multipart")
    and (find_spec("httpx2") or find_spec("httpx"))
)

if os.environ.get("BESSEMER_REQUIRE_FASTAPI") == "1" and (
    not reference_installed
    or not find_spec("httpx2")
    or not find_spec("email_validator")
):
    raise RuntimeError(
        "FastAPI comparison requires fastapi, python-multipart, httpx2 and email-validator"
    )


class BessemerContract(unittest.TestCase):
    api = bessemer
    client = TestClient
    scopes = SecurityScopes
    connection = HTTPConnection
    structures = datastructures
    task = BackgroundTask

    def test_first_result_seeds_cache_even_if_binding_requires_fresh_value(self):
        api = self.api
        app = api.FastAPI()
        calls = []

        async def count():
            calls.append(1)
            return len(calls)

        @app.get("/")
        async def index(
            first=api.Depends(count, use_cache=False),
            cached=api.Depends(count),
            new=api.Depends(count, use_cache=False),
            last=api.Depends(count),
        ):
            return [first, cached, new, last]

        with self.client(app) as client:
            self.assertEqual(client.get("/").json(), [1, 1, 2, 1])
            self.assertEqual(client.get("/").json(), [3, 3, 4, 3])

    def test_cached_parent_resolves_fresh_descendants_in_order(self):
        api = self.api
        app = api.FastAPI()
        calls = []

        async def resource():
            calls.append("open")
            try:
                yield len(calls)
            finally:
                calls.append("close")

        def child(value=api.Depends(resource, use_cache=False)):
            calls.append("child")
            return value

        def parent(value=api.Depends(child)):
            calls.append("parent")
            return value

        @app.get("/", dependencies=[api.Depends(parent)])
        async def index(value=api.Depends(parent)):
            return value

        @app.get("/scoped", dependencies=[api.Depends(parent)])
        async def scoped(scopes: self.scopes, value=api.Depends(parent)):
            return value

        for route in ("/", "/scoped"):
            calls.clear()
            with self.client(app) as client:
                self.assertEqual(client.get(route).json(), 1)
            self.assertEqual(
                calls, ["open", "child", "parent", "open", "close", "close"]
            )

    def test_overrides_do_not_merge_distinct_dependency_caches(self):
        api = self.api
        app = api.FastAPI()
        calls = []

        def first():
            return "first"

        def second():
            return "second"

        def override():
            calls.append(1)
            return len(calls)

        app.dependency_overrides = {first: override, second: override}

        @app.get("/")
        async def index(
            a=api.Depends(first), b=api.Depends(second), c=api.Depends(first)
        ):
            return [a, b, c]

        with self.client(app) as client:
            self.assertEqual(client.get("/").json(), [1, 2, 1])

    def test_scope_sets_share_only_the_right_dependencies(self):
        api = self.api
        app = api.FastAPI()
        sessions = []
        checks = []

        def session():
            sessions.append(1)
            return len(sessions)

        async def check(scopes: self.scopes, db=api.Depends(session)):
            checks.append(scopes.scopes)
            return [db, scopes.scopes]

        @app.get("/")
        async def index(
            a=api.Security(check, scopes=["read", "write"]),
            b=api.Security(check, scopes=["write", "read"]),
            c=api.Security(check, scopes=["read"]),
            db=api.Depends(session),
        ):
            return [a, b, c, db]

        with self.client(app) as client:
            both = [1, ["read", "write"]]
            self.assertEqual(client.get("/").json(), [both, both, [1, ["read"]], 1])
        self.assertEqual(checks, [["read", "write"], ["read"]])

    def test_request_mapping_and_query_helpers(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/items/{name}")
        async def index(name: str, request: api.Request):
            return [
                request["type"],
                request.get("path_params"),
                request["app"] is app,
                request.url.replace_query_params(page=2).query,
                request.query_params.getlist("tag"),
            ]

        with self.client(app) as client:
            response = client.get("/items/pen?tag=a&tag=b")
            self.assertEqual(
                response.json(), ["http", {"name": "pen"}, True, "page=2", ["a", "b"]]
            )

    def test_json_cached_including_mutations(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def index(request: api.Request):
            first = await request.json()
            first["parsed"] = True
            return await request.json()

        with self.client(app) as client:
            self.assertEqual(
                client.post("/", json={"x": 1}).json(), {"x": 1, "parsed": True}
            )

    def test_form_context_reuses_and_closes_files(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def index(request: api.Request):
            async with request.form() as form:
                same = form is await request.form()
                upload = form["file"]
                content = await upload.read()
            return [same, content.decode(), upload.file.closed]

        with self.client(app) as client:
            response = client.post("/", files={"file": ("notes.txt", b"hello")})
            self.assertEqual(response.json(), [True, "hello", True])

    def test_reversed_scope_order_is_visible_on_a_fresh_call(self):
        api = self.api
        app = api.FastAPI()

        async def inspect_scopes(scopes: self.scopes):
            return scopes.scopes

        @app.get("/")
        async def index(
            first=api.Security(inspect_scopes, scopes=["a", "b"]),
            second=api.Security(inspect_scopes, scopes=["b", "a"], use_cache=False),
            last=api.Security(inspect_scopes, scopes=["b", "a"]),
        ):
            return [first, second, last]

        with self.client(app) as client:
            self.assertEqual(
                client.get("/").json(), [["a", "b"], ["b", "a"], ["a", "b"]]
            )

    def test_connection_dependency_in_http_and_websocket(self):
        api = self.api
        app = api.FastAPI()

        def identify(connection: self.connection):
            return [
                connection.get("type"),
                connection.query_params["q"],
                connection.url.scheme,
            ]

        @app.get("/")
        async def read(info=api.Depends(identify)):
            return info

        @app.websocket("/ws")
        async def ws(socket: api.WebSocket, info=api.Depends(identify)):
            await socket.accept()
            await socket.send_json(info)
            await socket.close()

        with self.client(app) as client:
            self.assertEqual(client.get("/?q=a").json(), ["http", "a", "http"])
            with client.websocket_connect("/ws?q=b") as socket:
                self.assertEqual(socket.receive_json(), ["websocket", "b", "ws"])

    def test_form_limits_reject_only_oversized_fields_and_excess_parts(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def parse(request: api.Request):
            async with request.form(max_fields=1, max_files=1, max_part_size=4) as data:
                return sorted(data.keys())

        with self.client(app) as client:
            for options in [
                {"data": {"a": "1", "b": "2"}},
                {"data": {"a": "1234"}},
                {"files": {"f": ("a", b"1"), "g": ("b", b"2")}},
                {"files": {"f": ("a", b"1")}, "data": {"a": "12345"}},
            ]:
                with self.subTest(options=options):
                    self.assertEqual(client.post("/", **options).status_code, 400)
            ok = client.post("/", data={"k": "1234"}, files={"f": ("a", b"12345")})
            self.assertEqual(ok.json(), ["f", "k"])

    def test_class_endpoint_reverse_lookup(self):
        app = self.api.FastAPI()

        class Status:
            async def __call__(self):
                return 1

        app.get("/status")(Status())
        self.assertEqual(str(app.url_path_for("Status")), "/status")

    def test_repeated_headers_and_query_values_keep_their_wire_types(self):
        raw = [(b"x-test", b"a"), (b"x-test", b"b")]
        headers = self.structures.Headers(raw=raw)
        self.assertEqual(headers.raw, raw)
        self.assertEqual(headers.getlist("X-test"), ["a", "b"])
        params = self.structures.QueryParams([("id", 1), ("id", 2)])
        self.assertEqual(params.getlist("id"), ["1", "2"])
        url = self.structures.URL("https://user:old@example.org/a")
        self.assertEqual(
            str(url.replace(password="new", port=8443)),
            "https://user:new@example.org:8443/a",
        )
        self.assertEqual(str(url.replace(username=None)), "https://example.org/a")
        self.assertNotIn(":old@", repr(url))

    def test_background_collection_accepts_and_awaits_initial_tasks(self):
        events = []

        async def record():
            events.append("second")

        async def run():
            tasks = self.api.BackgroundTasks(tasks=[self.task(events.append, "first")])
            tasks.add_task(record)
            self.assertEqual(len(tasks.tasks), 2)
            await tasks()

        asyncio.run(run())
        self.assertEqual(events, ["first", "second"])

    def test_boolean_spellings_and_blank_optional_form_values(self):
        api = self.api
        app = api.FastAPI()

        @app.get("/{enabled}")
        async def read(enabled: bool, muted: bool):
            return [enabled, muted]

        @app.post("/")
        async def post(enabled: bool = api.Form(True), count: int = api.Form(3)):
            return [enabled, count]

        with self.client(app) as client:
            for yes, no in (("t", "f"), ("Y", "N"), ("yes", "Off"), ("1", "0")):
                with self.subTest(yes=yes):
                    self.assertEqual(
                        client.get(f"/{yes}?muted={no}").json(), [True, False]
                    )
            self.assertEqual(client.get("/no?muted=maybe").status_code, 422)
            self.assertEqual(
                client.post("/", data={"enabled": "", "count": ""}).json(), [True, 3]
            )
            self.assertEqual(
                client.post("/", data={"enabled": "n", "count": "0"}).json(), [False, 0]
            )

    def test_blank_required_form_field_counts_as_missing(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def save(name: str = api.Form(...)):
            return {"name": name}

        with self.client(app) as client:
            for files in (None, {"attachment": ("note.txt", b"text")}):
                with self.subTest(multipart=bool(files)):
                    response = client.post("/", data={"name": ""}, files=files)
                    self.assertEqual(response.status_code, 422)
                    error = response.json()["detail"][0]
                    self.assertEqual(error["type"], "missing")
                    self.assertEqual(error["loc"], ["body", "name"])
                    ok = client.post("/", data={"name": " "}, files=files)
                    self.assertEqual(ok.json(), {"name": " "})

    def test_override_for_shared_resource_ignores_unrelated_scopes(self):
        api = self.api
        app = api.FastAPI()
        calls = []

        def session():
            raise AssertionError("should be overridden")

        def fake():
            calls.append(1)
            return len(calls)

        async def check(scopes: self.scopes, db=api.Depends(session)):
            return [db, scopes.scopes]

        @app.get("/")
        async def read(
            first=api.Security(check, scopes=["read"]),
            second=api.Security(check, scopes=["write"]),
            db=api.Depends(session),
        ):
            return [first, second, db]

        app.dependency_overrides[session] = fake
        with self.client(app) as client:
            self.assertEqual(client.get("/").json(), [[1, ["read"]], [1, ["write"]], 1])

    @unittest.skipUnless(find_spec("pydantic"), "array parameters require Pydantic")
    def test_route_binding_and_error_status(self):
        api = self.api
        app = api.FastAPI()
        router = api.APIRouter(prefix="/inventory")

        @router.get("/{product_id}")
        async def read(
            product_id: int,
            page: int = api.Query(1, ge=1, alias="p"),
            store: str = api.Header(alias="x-shop"),
            tag: list[str] = api.Query(),
        ):
            if product_id == 9:
                raise api.HTTPException(
                    409, "unavailable", headers={"x-stock": "empty"}
                )
            return [product_id, page, store, tag]

        app.include_router(router, prefix="/v1")
        with self.client(app, headers={"x-shop": "A"}) as client:
            root = "/v1/inventory/"
            self.assertEqual(
                client.get(root + "7?p=2&tag=a&tag=b").json(), [7, 2, "A", ["a", "b"]]
            )
            for path in ("7", "bad?tag=a", "7?p=0&tag=a"):
                with self.subTest(path=path):
                    self.assertEqual(client.get(root + path).status_code, 422)
            conflict = client.get(root + "9?tag=a")
            self.assertEqual(
                (conflict.status_code, conflict.json(), conflict.headers["x-stock"]),
                (409, {"detail": "unavailable"}, "empty"),
            )

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_response_model_and_dependency_headers(self):
        from pydantic import BaseModel, Field

        api = self.api
        app = api.FastAPI()

        class Product(BaseModel):
            sku: int = Field(serialization_alias="id")
            note: str | None = None

        def update(response: api.Response):
            response.headers["x-warehouse"] = "south"
            response.status_code = 202

        @app.post(
            "/",
            response_model=Product,
            response_model_exclude_none=True,
            dependencies=[api.Depends(update)],
        )
        async def post(item: Product):
            return {"sku": item.sku, "private": "internal"}

        with self.client(app) as client:
            response = client.post("/", json={"sku": "4"})
            self.assertEqual(
                (
                    response.status_code,
                    response.json(),
                    response.headers.get("x-warehouse"),
                ),
                (202, {"id": 4}, "south"),
            )
            self.assertEqual(client.post("/", json={}).status_code, 422)


if reference_installed:
    import fastapi
    import test_openapi_parity
    import test_parameter_parity
    from fastapi import datastructures as reference_structures
    from fastapi.requests import HTTPConnection as ReferenceConnection
    from fastapi.responses import JSONResponse as ReferenceJSONResponse
    from fastapi.security import SecurityScopes as ReferenceScopes
    from fastapi.testclient import TestClient as ReferenceClient
    from fastapi.utils import generate_unique_id as reference_id
    from starlette.background import BackgroundTask as ReferenceTask

    class FastAPISurface(unittest.TestCase):
        def test_application_router_and_marker_keywords(self):
            for name in (
                "FastAPI",
                "APIRouter",
                "Body",
                "Cookie",
                "Depends",
                "File",
                "Form",
                "Header",
                "Path",
                "Query",
                "Security",
            ):
                with self.subTest(name=name):
                    expected = inspect.signature(getattr(fastapi, name)).parameters
                    actual = inspect.signature(getattr(bessemer, name)).parameters
                    self.assertFalse(expected.keys() - actual.keys())

        def test_typed_operation_is_readable_by_the_reference_model(self):
            from bessemer.utils import generate_unique_id
            from fastapi.openapi.models import OpenAPI
            from pydantic import BaseModel

            class Item(BaseModel):
                id: int
                code: str

            def contract(api, operation_id):
                app = api.FastAPI(
                    title="Example", generate_unique_id_function=operation_id
                )

                @app.post("/items/{item_id}", response_model=Item)
                async def create(item: Item, item_id: int):
                    return item

                document = app.openapi()
                OpenAPI.model_validate(document)
                operation = document["paths"]["/items/{item_id}"]["post"]

                def schema(section):
                    model = section["content"]["application/json"]["schema"]
                    if "$ref" in model:
                        name = model["$ref"].rsplit("/", 1)[1]
                        model = document["components"]["schemas"][name]
                    return model["required"], model["properties"]

                return (
                    operation["operationId"],
                    schema(operation["requestBody"]),
                    schema(operation["responses"]["200"]),
                )

            self.assertEqual(
                contract(bessemer, generate_unique_id), contract(fastapi, reference_id)
            )

        def test_fastapi_exports_and_status_values(self):
            for name, value in vars(fastapi).items():
                if callable(value) and not name.startswith("_"):
                    with self.subTest(export=name):
                        self.assertTrue(callable(getattr(bessemer, name)))
            for name, value in vars(fastapi.status).items():
                if name.startswith(("HTTP_", "WS_")):
                    with self.subTest(status=name):
                        self.assertEqual(getattr(bessemer.status, name), value)

    class FastAPIContract(BessemerContract):
        api = fastapi
        client = ReferenceClient
        scopes = ReferenceScopes
        connection = ReferenceConnection
        structures = reference_structures
        task = ReferenceTask

    class FastAPIOpenAPI(test_openapi_parity.OpenAPIParityTests):
        app = fastapi.FastAPI
        response = ReferenceJSONResponse
        operation_id = staticmethod(reference_id)

    class FastAPIParameters(test_parameter_parity.ParameterModelTests):
        api = fastapi
        client = ReferenceClient
