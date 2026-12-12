"""OpenAPI options run against the installed Bessemer and FastAPI APIs."""

import unittest
from importlib.util import find_spec

import bessemer
from bessemer.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from bessemer.testclient import TestClient

PYDANTIC = find_spec("pydantic") is not None


def resolve(document, schema):
    if "$ref" in schema:
        return document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    return schema


def fields(document, payload):
    schema = payload["content"]["application/json"]["schema"]
    return resolve(document, schema)["properties"]


class DocsContract(unittest.TestCase):
    api = bessemer
    client = TestClient

    def test_interactive_docs_redirect_and_prefix(self):
        app = self.api.FastAPI(
            title="Inventory",
            root_path="/api",
            openapi_url="/spec",
            docs_url="/explore",
            redoc_url="/reference",
            swagger_ui_oauth2_redirect_url="/return",
            swagger_ui_parameters={"deepLinking": False, "docExpansion": "none"},
            swagger_ui_init_oauth={
                "clientId": "public-client",
                "usePkceWithAuthorizationCodeGrant": True,
            },
        )
        with self.client(app) as client:
            page = client.get("/explore")
            self.assertEqual(page.status_code, 200)
            for value in (
                "SwaggerUIBundle",
                "Inventory - Swagger UI",
                "/api/spec",
                "/api/return",
                '"deepLinking": false',
                '"docExpansion": "none"',
                "ui.initOAuth(",
                "public-client",
            ):
                self.assertIn(value, page.text)
            self.assertIn("swaggerUIRedirectOauth2", client.get("/return").text)
            redoc = client.get("/reference")
            self.assertEqual(redoc.status_code, 200)
            self.assertIn('spec-url="/api/spec"', redoc.text)
            self.assertIn("redoc.standalone.js", redoc.text)
            self.assertEqual(client.get("/spec").json()["paths"], {})

    def test_webhooks_and_callbacks_are_only_in_the_schema(self):
        api = self.api
        hooks = api.APIRouter()
        callbacks = api.APIRouter()
        url = "{$request.body#/destination}/receipt/{$request.body#/id}"

        @hooks.post("order.created", status_code=202)
        def created(payload: dict):
            return payload

        @callbacks.post(url, name="receipt", status_code=201)
        def notify(payload: dict):
            return payload

        app = api.FastAPI(webhooks=hooks)

        @app.webhooks.post("order.closed")
        def closed(payload: dict):
            return payload

        @app.post("/order", callbacks=callbacks.routes)
        def order(payload: dict):
            return payload

        document = app.openapi()
        self.assertEqual(list(document["paths"]), ["/order"])
        self.assertEqual(set(document["webhooks"]), {"order.created", "order.closed"})
        webhook = document["webhooks"]["order.created"]["post"]
        callback = document["paths"]["/order"]["post"]["callbacks"]["receipt"][url][
            "post"
        ]
        for operation, status in ((webhook, "202"), (callback, "201")):
            self.assertTrue(operation["requestBody"]["required"])
            self.assertIn(status, operation["responses"])
            self.assertIn("422", operation["responses"])

    def test_callbacks_are_inherited_at_each_registration_level(self):
        api = self.api

        def callback(name):
            routes = api.APIRouter()

            @routes.post("{$request.body#/" + name + "}", name=name)
            def notify(payload: dict):
                return payload

            return routes.routes

        app = api.FastAPI(callbacks=callback("global"))
        router = api.APIRouter(callbacks=callback("router"))

        @router.post("/order", callbacks=callback("endpoint"))
        def order(payload: dict):
            return payload

        app.include_router(router, prefix="/v1", callbacks=callback("include"))
        op = app.openapi()["paths"]["/v1/order"]["post"]
        self.assertEqual(
            set(op["callbacks"]), {"global", "router", "include", "endpoint"}
        )

    @unittest.skipUnless(PYDANTIC, "optional Pydantic v2 is not installed")
    def test_separate_schemas_control_nested_aliases_and_additional_responses(self):
        from pydantic import BaseModel, Field

        class Item(BaseModel):
            key: str = Field(
                validation_alias="incoming", serialization_alias="outgoing"
            )

        class Envelope(BaseModel):
            item: Item

        for separate in (False, True):
            with self.subTest(separate=separate):
                app = self.api.FastAPI(separate_input_output_schemas=separate)

                @app.webhooks.post(
                    "item",
                    response_model=Envelope,
                    responses={409: {"model": Envelope}},
                )
                def event(data: Envelope):
                    return data

                document = app.openapi()
                op = document["webhooks"]["item"]["post"]

                def nested(payload, document=document):
                    item = fields(document, payload)["item"]
                    return set(resolve(document, item)["properties"])

                self.assertEqual(nested(op["requestBody"]), {"incoming"})
                for code in ("200", "409"):
                    expected = {"outgoing"} if separate else {"incoming"}
                    self.assertEqual(nested(op["responses"][code]), expected)

    @unittest.skipUnless(PYDANTIC, "optional Pydantic v2 is not installed")
    def test_computed_fields_remain_output_only_in_shared_mode(self):
        from pydantic import BaseModel, computed_field

        class Item(BaseModel):
            name: str

            @computed_field
            @property
            def display(self) -> str:
                return self.name.upper()

        app = self.api.FastAPI(separate_input_output_schemas=False)

        @app.post("/items")
        def items(item: Item) -> Item:
            return item

        document = app.openapi()
        op = document["paths"]["/items"]["post"]
        self.assertNotIn("display", fields(document, op["requestBody"]))
        self.assertIn("display", fields(document, op["responses"]["200"]))


if find_spec("fastapi") and (find_spec("httpx") or find_spec("httpx2")):
    import fastapi
    from fastapi.testclient import TestClient as ReferenceClient

    class FastAPIDocsContract(DocsContract):
        api = fastapi
        client = ReferenceClient


class DocumentationAssets(unittest.TestCase):
    def test_bundled_reference_remains_self_contained(self):
        app = bessemer.App(docs_url="/docs")
        routes = app._export_routes()
        self.assertEqual(
            [route["path"] for route in routes], ["/openapi.json", "/docs"]
        )
        self.assertNotIn(b"<script src=", routes[1]["content"])

    def test_mounted_pages_are_native_and_redirect_can_be_disabled(self):
        outer = bessemer.App(root_path="/proxy")
        child = bessemer.App(
            docs_url="/docs",
            redoc_url="/reference",
            swagger_ui_oauth2_redirect_url=None,
        )
        outer.mount("/v1", child)
        assets = {route["path"]: route for route in outer._export_routes()}
        for path in ("/v1/docs", "/v1/reference"):
            self.assertEqual(assets[path]["tier"], 0)
            self.assertIn(b"/proxy/v1/openapi.json", assets[path]["content"])
        self.assertNotIn("/v1/docs/oauth2-redirect", assets)
        self.assertNotIn(b"oauth2RedirectUrl", assets["/v1/docs"]["content"])

    def test_custom_asset_urls_and_inline_options_are_escaped(self):
        text = "</script><script>unsafe()</script>"
        page = get_swagger_ui_html(
            title=text,
            openapi_url=text,
            swagger_js_url="/local.js",
            swagger_css_url="/local.css",
            swagger_ui_parameters={"x-name": text},
            init_oauth={"appName": text},
        )
        self.assertIn(b"/local.js", page.body)
        self.assertIn(b"/local.css", page.body)
        self.assertNotIn(text.encode(), page.body)
        self.assertIn(b"\\u003c", page.body)
        redoc = get_redoc_html(
            title=text,
            openapi_url=text,
            redoc_js_url="/redoc.js",
            with_google_fonts=False,
        )
        self.assertNotIn(text.encode(), redoc.body)
        self.assertIn(b"/redoc.js", redoc.body)
        self.assertNotIn(b"https://", redoc.body)
        self.assertIn(
            b"swaggerUIRedirectOauth2", get_swagger_ui_oauth2_redirect_html().body
        )

    def test_invalid_or_colliding_documentation_paths_are_rejected(self):
        for options in (
            {"redoc_url": "/reference/{id}"},
            {"docs_url": "/docs", "swagger_ui_oauth2_redirect_url": "/oauth/{id}"},
            {"docs_url": "/same", "redoc_url": "/same"},
            {
                "docs_url": "/docs",
                "swagger_ui_parameters": {},
                "redoc_url": "/docs/oauth2-redirect",
            },
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                bessemer.App(**options).build()

    def test_webhooks_are_frozen_with_the_generated_schema(self):
        app = bessemer.App()
        app.openapi()
        with self.assertRaises(RuntimeError):
            app.webhooks.post("late")(lambda: None)

    def test_callback_expressions_never_become_native_routes(self):
        callbacks = bessemer.APIRouter()
        callbacks.post("{$request.body#/url}")(lambda: None)
        with self.assertRaises(ValueError):
            bessemer.App().include_router(callbacks, prefix="/v1")
