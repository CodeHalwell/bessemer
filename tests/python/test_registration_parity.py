"""Porting handwritten routes, default-bound inputs and typed collections."""

# ruff: noqa: B008
import unittest
from importlib.util import find_spec

import bessemer
from bessemer.routing import APIRoute
from bessemer.testclient import TestClient
from test_fastapi_reference import reference_installed


class Registration(unittest.TestCase):
    api = bessemer
    client = TestClient
    route = APIRoute

    def test_routes_constructor_and_trace(self):
        async def read(item: int):
            return {"id": item}

        app = self.api.FastAPI(
            routes=[
                self.route("/items/{item}", read, methods=["GET", "PUT"], name="fetch")
            ]
        )

        @app.trace("/trace")
        async def trace():
            return {"ok": True}

        with self.client(app) as client:
            self.assertEqual(client.get("/items/1").json(), {"id": 1})
            self.assertEqual(client.put("/items/2").json(), {"id": 2})
            self.assertEqual(client.request("TRACE", "/trace").json(), {"ok": True})
            self.assertEqual(str(app.url_path_for("fetch", item="4")), "/items/4")

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_response_fields_as_lists(self):
        from pydantic import BaseModel

        class Profile(BaseModel):
            name: str
            email: str

        app = self.api.FastAPI()

        @app.get("/", response_model=Profile, response_model_include=["name"])
        async def profile():
            return {"name": "Alice", "email": "a@example.org"}

        with self.client(app) as client:
            self.assertEqual(client.get("/").json(), {"name": "Alice"})

    @unittest.skipUnless(find_spec("starlette"), "requires Starlette")
    def test_host_routing_and_capture(self):
        from starlette.responses import PlainTextResponse

        async def hosted(scope, receive, send):
            await PlainTextResponse(scope["path_params"]["tenant"])(
                scope, receive, send
            )

        app = self.api.FastAPI()
        app.host("{tenant}.example.org", app=hosted)
        app.host("example.net", app=PlainTextResponse("net"))
        with self.client(app) as client:
            self.assertEqual(
                client.get("/x", headers={"Host": "abc.example.org"}).text, "abc"
            )
            self.assertEqual(
                client.get("/", headers={"Host": "example.net"}).text, "net"
            )
            self.assertEqual(
                client.get("/x", headers={"Host": "example.org"}).status_code, 404
            )

    def test_alternate_openapi_document(self):
        from importlib import import_module

        api = self.api
        app = api.FastAPI()

        @app.get("/items")
        def items():
            return []

        helper = import_module(api.__name__ + ".openapi.utils")
        generated = helper.get_openapi(
            title="Public",
            version="2",
            routes=app.routes,
            tags=[{"name": "items"}],
            external_docs={"url": "https://example.org/"},
        )
        self.assertEqual(generated["info"]["title"], "Public")
        self.assertEqual(generated["info"]["version"], "2")
        self.assertIn("/items", generated["paths"])
        self.assertEqual(generated["tags"], [{"name": "items"}])
        self.assertNotEqual(app.openapi()["info"]["title"], "Public")

    def test_route_class_decorates_included_handler(self):
        class Timed(self.route):
            def get_route_handler(self):
                original = super().get_route_handler()

                async def decorated(request):
                    result = await original(request)
                    result.headers["x-handler"] = "wrapped"
                    return result

                return decorated

        app = self.api.FastAPI()
        router = self.api.APIRouter(route_class=Timed)

        @router.get("/items/{item}")
        async def read(item: int):
            return item

        router.add_api_route("/plain/{item}", read, route_class_override=self.route)
        app.include_router(router, prefix="/v1")
        with self.client(app) as client:
            result = client.get("/v1/items/41")
            self.assertEqual(result.json(), 41)
            self.assertEqual(result.headers["x-handler"], "wrapped")
            self.assertNotIn("x-handler", client.get("/v1/plain/2").headers)

    def test_unannotated_parameters(self):
        api = self.api
        app = api.FastAPI()

        def take(x=None):
            return x

        @app.get("/{name}")
        async def read(name, value=api.Depends(take), count=5):
            return [name, value, count]

        with self.client(app) as client:
            self.assertEqual(client.get("/hello").json(), ["hello", None, 5])
            self.assertEqual(
                client.get("/hello?count=8&x=12").json(), ["hello", "12", "8"]
            )

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_typed_json_collections(self):
        app = self.api.FastAPI()

        @app.post("/mapping")
        async def mapping(data: dict[str, list[int]]):
            return data

        @app.post("/list")
        async def names(items: list[str]):
            return items

        with self.client(app) as client:
            self.assertEqual(
                client.post("/mapping", json={"a": ["1", 2]}).json(), {"a": [1, 2]}
            )
            bad = client.post("/mapping", json={"a": [0, "x"]})
            self.assertEqual(bad.status_code, 422)
            self.assertEqual(bad.json()["detail"][0]["loc"], ["body", "a", 1])
            self.assertEqual(client.post("/list", json=["a"]).json(), ["a"])
            self.assertEqual(client.post("/list", json=[1]).status_code, 422)

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_mixed_union_inputs(self):
        api = self.api
        app = api.FastAPI()

        @app.post("/")
        async def convert(q: int | str, value: int | list[int] = api.Body()):
            return [q, value]

        with self.client(app) as client:
            self.assertEqual(client.post("/?q=1", json=["2"]).json(), ["1", [2]])
            self.assertEqual(client.post("/?q=1", json="3").json(), ["1", 3])
            self.assertEqual(client.post("/?q=1", json=["x"]).status_code, 422)

    @unittest.skipUnless(find_spec("starlette"), "requires Starlette")
    def test_initial_starlette_route(self):
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        async def route(request):
            return JSONResponse({"value": request.path_params["n"]})

        app = self.api.FastAPI(routes=[Route("/item/{n:int}", route)])
        with self.client(app) as client:
            self.assertEqual(client.get("/item/42").json(), {"value": 42})


class NativeRegistration(unittest.TestCase):
    def test_request_handler_path_parameters(self):
        app = bessemer.App()

        async def post(request):
            return bessemer.JSONResponse({"name": request.path_params["name"]})

        app.add_route("/item/{name}", post, methods=["POST"])
        with TestClient(app) as client:
            self.assertEqual(client.post("/item/pen").json(), {"name": "pen"})


if reference_installed:
    import fastapi
    from fastapi.routing import APIRoute as ReferenceRoute
    from fastapi.testclient import TestClient as ReferenceClient

    class FastAPIRegistration(Registration):
        api = fastapi
        client = ReferenceClient
        route = ReferenceRoute
