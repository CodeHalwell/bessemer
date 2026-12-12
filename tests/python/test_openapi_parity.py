"""OpenAPI operation semantics checked against FastAPI 0.165.0."""

import unittest
from importlib.util import find_spec

from bessemer import App, JSONResponse
from bessemer.utils import generate_unique_id


class OpenAPIParityTests(unittest.TestCase):
    app = App
    response = JSONResponse
    operation_id = staticmethod(generate_unique_id)

    def test_form_components_resolve_after_normalization_collisions(self):
        from typing import Annotated

        from bessemer import Form

        app = App(generate_unique_id_function=lambda route: route.name)
        names = ("users/create", "users:create")
        for index, name in enumerate(names):

            @app.post(f"/form/{index}", name=name)
            async def submit(user: Annotated[str, Form()]):
                return user

        document = app.openapi()
        components = document["components"]["schemas"]
        keys = set()
        for index, name in enumerate(names):
            operation = document["paths"][f"/form/{index}"]["post"]
            self.assertEqual(operation["operationId"], name)
            content = operation["requestBody"]["content"]
            ref = content["application/x-www-form-urlencoded"]["schema"]["$ref"]
            key = ref.removeprefix("#/components/schemas/")
            self.assertRegex(key, r"^[a-zA-Z0-9._-]+$")
            self.assertEqual(components[key]["title"], f"Body_{name}")
            keys.add(key)
        self.assertIn("Body_users_create", keys)
        self.assertEqual(len(keys), 2)

    def test_extra_lists_extend_generated_tags_and_required_path_parameters(self):
        app = self.app()
        extra = {"name": "x-id", "in": "header", "schema": {"type": "string"}}

        @app.get(
            "/items/{item_id}",
            tags=["items"],
            openapi_extra={"tags": ["admin"], "parameters": [extra]},
        )
        def read(item_id: int):
            return item_id

        operation = app.openapi()["paths"]["/items/{item_id}"]["get"]
        self.assertEqual(operation["tags"], ["items", "admin"])
        path, header = operation["parameters"]
        self.assertEqual(
            (path["name"], path["in"], path["required"]), ("item_id", "path", True)
        )
        self.assertEqual(header, extra)

    def test_declared_response_ranges_and_default_cover_validation_errors(self):
        for key, expected, phrase in (
            ("4xx", "4XX", "Client Error"),
            ("DEFAULT", "default", "Default Response"),
            ("5XX", "5XX", "Server Error"),
        ):
            with self.subTest(key=key):
                app = self.app()

                @app.get("/", responses={key: {}})
                def read(page: int):
                    return page

                responses = app.openapi()["paths"]["/"]["get"]["responses"]
                self.assertEqual(responses[expected], {"description": phrase})
                self.assertEqual("422" in responses, key == "5XX")

    def test_explicit_validation_response_replaces_generated_json(self):
        app = self.app()
        error = {
            "description": "Bad page",
            "content": {"text/plain": {"schema": {"type": "string"}}},
        }

        @app.get("/", responses={422: error})
        def read(page: int):
            return page

        self.assertEqual(app.openapi()["paths"]["/"]["get"]["responses"]["422"], error)

    def test_additional_model_uses_route_media_and_preserves_schema_metadata(self):
        class VendorJSON(self.response):
            media_type = "application/vnd.example+json"

        app = self.app()
        schema = {"description": "Missing item"}
        content = {VendorJSON.media_type: {"schema": schema}}

        @app.get(
            "/",
            response_class=VendorJSON,
            responses={404: {"model": str, "content": content}},
        )
        def read():
            return "OK"

        response = app.openapi()["paths"]["/"]["get"]["responses"]["404"]
        self.assertEqual(list(response["content"]), [VendorJSON.media_type])
        generated = response["content"][VendorJSON.media_type]["schema"]
        self.assertEqual(generated["type"], "string")
        self.assertEqual(generated["description"], "Missing item")
        self.assertEqual(schema, {"description": "Missing item"})

    @unittest.skipUnless(find_spec("pydantic"), "optional Pydantic v2 is not installed")
    def test_additional_model_replaces_success_schema_without_blending_fields(self):
        from pydantic import BaseModel

        class Original(BaseModel):
            name: str

        class Published(BaseModel):
            id: int

        app = self.app()

        @app.get("/", response_model=Original, responses={200: {"model": Published}})
        def read():
            return {}

        document = app.openapi()
        response = document["paths"]["/"]["get"]["responses"]["200"]
        schema = response["content"]["application/json"]["schema"]
        if "$ref" in schema:
            schema = document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
        self.assertEqual(list(schema["properties"]), ["id"])
        self.assertEqual(schema["required"], ["id"])

    def test_public_description_stops_at_form_feed_and_summary_uses_route_name(self):
        app = self.app()

        @app.get("/", name="read_item")
        def read():
            """Public details.\fInternal documentation."""
            return 1

        operation = app.openapi()["paths"]["/"]["get"]
        self.assertEqual(operation["description"], "Public details.")
        self.assertEqual(operation["summary"], "Read Item")

    def test_callable_instance_has_a_name_for_summary_and_client_operation_id(self):
        class Handler:
            def __call__(self):
                return 1

        app = self.app(generate_unique_id_function=self.operation_id)
        app.get("/items")(Handler())
        operation = app.openapi()["paths"]["/items"]["get"]
        self.assertEqual(operation["operationId"], "Handler_items_get")
        self.assertEqual(operation["summary"], "Handler")


def _schema(section):
    return section["content"]["application/json"]["schema"]


@unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
class GeneratedClientContracts(unittest.TestCase):
    """Compare entire documents, including reference names used by client generators."""

    maxDiff = None

    def contract(self, register, *, separate=True):
        import bessemer

        def document(api, generator):
            app = api.FastAPI(
                title="Inventory",
                generate_unique_id_function=generator,
                separate_input_output_schemas=separate,
            )
            register(app, api)
            return app.openapi()

        actual = document(bessemer, generate_unique_id)
        if find_spec("fastapi"):
            import fastapi
            from fastapi.openapi.models import OpenAPI
            from fastapi.utils import generate_unique_id as reference_id

            expected = document(fastapi, reference_id)
            for value in (expected, actual):
                OpenAPI.model_validate(value)
            self.assertEqual(actual, expected)
        return actual

    def test_item_identity_and_defaults(self):
        from pydantic import BaseModel

        class Item(BaseModel):
            id: int
            code: str
            note: str | None = None
            stock: int = 0
            active: bool = False

        def register(app, api):
            @app.post("/items/{item_id}", response_model=Item)
            async def create(item: Item, item_id: int, label: str | None = None):
                return item

            @app.post("/optional")
            def save(item: Item | None = None) -> list[Item]:
                return [] if item is None else [item]

        document = self.contract(register)
        operation = document["paths"]["/items/{item_id}"]["post"]
        self.assertEqual(operation["operationId"], "create_items__item_id__post")
        ref = {"$ref": "#/components/schemas/Item"}
        self.assertEqual(_schema(operation["requestBody"]), ref)
        self.assertEqual(_schema(operation["responses"]["200"]), ref)
        model = document["components"]["schemas"]["Item"]
        self.assertEqual(model["required"], ["id", "code"])
        self.assertNotIn("default", model["properties"]["note"])
        self.assertIs(model["properties"]["active"]["default"], False)
        self.assertEqual(model["properties"]["stock"]["default"], 0)
        optional = document["paths"]["/optional"]["post"]
        self.assertNotIn("required", optional["requestBody"])
        self.assertEqual(_schema(optional["requestBody"])["anyOf"][0], ref)
        self.assertEqual(_schema(optional["responses"]["200"])["items"], ref)

    def test_nested_aliases_embedded_models_and_error_responses(self):
        from pydantic import BaseModel, Field

        class Product(BaseModel):
            key: int = Field(validation_alias="sku", serialization_alias="id")

        class Envelope(BaseModel):
            products: list[Product]

        def register(app, api):
            @app.post("/update", responses={409: {"model": Envelope}})
            def update(value: Envelope, old: Product) -> Envelope:
                return value

        for separate in (True, False):
            with self.subTest(separate=separate):
                document = self.contract(register, separate=separate)
                models = document["components"]["schemas"]
                output = "Product-Output" if separate else "Product"
                field = "id" if separate else "sku"
                self.assertIn(field, models[output]["properties"])
                op = document["paths"]["/update"]["post"]
                self.assertEqual(
                    _schema(op["responses"]["200"]), _schema(op["responses"]["409"])
                )
                self.assertIn("Body_update_update_post", models)

    def test_self_references_and_duplicate_names_across_models(self):
        from pydantic import BaseModel, create_model

        class Node(BaseModel):
            children: list["Node"] = []

        text = create_model("Leaf", value=(str, ...))
        count = create_model("Leaf", value=(int, ...))
        first = create_model("First", leaf=(text, ...))
        second = create_model("Second", leaf=(count, ...))

        def register(app, api):
            @app.post("/tree")
            def tree(root: Node) -> Node:
                return root

            @app.get("/first", response_model=first)
            def read_first():
                return {}

            @app.get("/second", response_model=second)
            def read_second():
                return {}

        document = self.contract(register)
        models = document["components"]["schemas"]
        for name, kind in (("First", "string"), ("Second", "integer")):
            leaf = models[name]["properties"]["leaf"]["$ref"].rsplit("/", 1)[1]
            self.assertEqual(models[leaf]["properties"]["value"]["type"], kind)
        schema = _schema(document["paths"]["/tree"]["post"]["requestBody"])
        root = models[schema["$ref"].rsplit("/", 1)[1]]
        self.assertEqual(root["properties"]["children"]["items"], schema)

    def test_body_constraints_and_options_share_model_references(self):
        from typing import Annotated

        from pydantic import BaseModel, computed_field

        class A(BaseModel):
            a: int

            @computed_field
            @property
            def value(self) -> int:
                return self.a

        class B(BaseModel):
            b: str

        def register(app, api):
            @app.post("/bounded")
            async def bounded(
                values: Annotated[list[A], api.Body(min_length=1, max_length=4)],
            ) -> list[A]:
                return values

            @app.post("/first")
            async def first(
                values: Annotated[list[A], api.Body(fail_fast=True)],
            ) -> list[A]:
                return values

            @app.post("/choice")
            async def choice(
                value: Annotated[A | B, api.Body(union_mode="left_to_right")],
            ) -> A | B:
                return value

            @app.post("/optional")
            async def nullable(value: A | B | None = None, x: int | str | None = None):
                return value

        document = self.contract(register)
        self.assertNotIn("A", document["components"]["schemas"])
        bounded = document["paths"]["/bounded"]["post"]
        body = _schema(bounded["requestBody"])
        self.assertEqual((body["minItems"], body["maxItems"]), (1, 4))
        self.assertEqual(body["items"]["$ref"], "#/components/schemas/A-Input")
        result = _schema(bounded["responses"]["200"])
        self.assertEqual(result["items"]["$ref"], "#/components/schemas/A-Output")
        choice = document["paths"]["/choice"]["post"]
        self.assertEqual(_schema(choice["requestBody"])["anyOf"][0], body["items"])

    def test_openapi_helper_uses_named_components_without_mutating_the_app(self):
        from bessemer.openapi.utils import get_openapi
        from pydantic import BaseModel

        class Item(BaseModel):
            name: str

        app = App()

        @app.get("/items", response_model=Item)
        def read():
            return {}

        @app.get("/fixed", response_model=Item, operation_id="lookup")
        def fixed():
            return {}

        @app.get(
            "/custom",
            response_model=Item,
            generate_unique_id_function=lambda route: "custom",
        )
        def other():
            return {}

        legacy = app.openapi()
        fresh = get_openapi(title="Public", version="2", routes=app.routes)
        self.assertEqual(app.openapi(), legacy)
        operation = legacy["paths"]["/items"]["get"]
        self.assertEqual(operation["operationId"], "read_get__items")
        self.assertIn("properties", _schema(operation["responses"]["200"]))
        for path, expected in (
            ("/items", "read_items_get"),
            ("/fixed", "lookup"),
            ("/custom", "custom"),
        ):
            operation = fresh["paths"][path]["get"]
            self.assertEqual(operation["operationId"], expected)
            self.assertEqual(
                _schema(operation["responses"]["200"]),
                {"$ref": "#/components/schemas/Item"},
            )

    @unittest.skipUnless(find_spec("python_multipart"), "requires form parsing")
    def test_form_required_even_with_all_field_defaults(self):
        from typing import Annotated

        from pydantic import BaseModel, Field

        class Filters(BaseModel):
            page: int = Field(1, serialization_alias="current")
            match: str | None = None

        def register(app, api):
            @app.post("/filter")
            def find(value: Annotated[Filters, api.Form()]) -> Filters:
                return value

            @app.post("/maybe")
            def optional(value: Annotated[Filters | None, api.Form()] = None):
                return value

        document = self.contract(register)
        body = document["paths"]["/filter"]["post"]["requestBody"]
        self.assertTrue(body["required"])
        self.assertEqual(
            body["content"]["application/x-www-form-urlencoded"]["schema"],
            {"$ref": "#/components/schemas/Filters-Input"},
        )
        optional = document["paths"]["/maybe"]["post"]["requestBody"]
        self.assertNotIn("required", optional)
        self.assertIn("Body_optional_maybe_post", document["components"]["schemas"])
