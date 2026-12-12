"""Contracts from the full-stack and barcode application migrations."""

import unittest
from importlib.util import find_spec
from types import SimpleNamespace

import bessemer
from bessemer.testclient import TestClient
from test_fastapi_reference import reference_installed


class MigrationTests(unittest.TestCase):
    api = bessemer
    client = TestClient

    @unittest.skipUnless(find_spec("pydantic"), "requires Pydantic")
    def test_response_models_read_attributes_and_filter_nested_fields(self):
        from pydantic import BaseModel

        class Item(BaseModel):
            value: int

        class Page(BaseModel):
            items: list[Item]

        app = self.api.FastAPI()

        async def read():
            row = SimpleNamespace(value=2, internal="omitted")
            return SimpleNamespace(items=[row], hidden=True)

        app.get("/default", response_model=Page)(read)
        app.get(
            "/custom",
            response_model=Page,
            response_class=self.api.responses.JSONResponse,
        )(read)

        @app.get("/invalid", response_model=Item)
        async def invalid():
            return SimpleNamespace(other=True)

        with self.client(app, raise_server_exceptions=False) as client:
            for path in ("/default", "/custom"):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"items": [{"value": 2}]})
            self.assertEqual(client.get("/invalid").status_code, 500)

    @unittest.skipUnless(find_spec("starlette"), "requires Starlette")
    def test_starlette_preflight_precedes_route_matching(self):
        from starlette.middleware.cors import CORSMiddleware

        origin = "https://shop.example.org"
        app = self.api.FastAPI()
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[origin],
            allow_credentials=True,
            allow_methods=["POST"],
            allow_headers=["X-Trace"],
        )
        called = []

        @app.post("/items")
        async def post():
            called.append(True)
            return {"created": True}

        headers = {
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-Trace",
        }
        with self.client(app) as client:
            response = client.options("/items", headers=headers)
            self.assertEqual((response.status_code, response.content), (200, b"OK"))
            self.assertEqual(response.headers["access-control-allow-origin"], origin)
            self.assertEqual(
                response.headers["access-control-allow-credentials"], "true"
            )
            self.assertIn("POST", response.headers["access-control-allow-methods"])
            for override in (
                {"Origin": "https://other.example.org"},
                {"Access-Control-Request-Method": "DELETE"},
            ):
                denied = client.options("/items", headers=headers | override)
                self.assertIn(denied.status_code, (400, 403))
            self.assertEqual(called, [])
            response = client.post("/items", headers={"Origin": origin})
            self.assertEqual(response.headers["access-control-allow-origin"], origin)
            self.assertEqual(called, [True])


if reference_installed:
    import fastapi
    from fastapi.testclient import TestClient as FastAPIClient
    from starlette.middleware.cors import CORSMiddleware
    from starlette.testclient import TestClient as HostedClient

    class FastAPIMigrationTests(MigrationTests):
        api = fastapi
        client = FastAPIClient

    class HostedMigrationTests(MigrationTests):
        client = HostedClient

    class ClientSchemaTests(unittest.TestCase):
        def test_custom_operation_ids_keep_password_and_response_schemas(self):
            from pydantic import BaseModel

            class Token(BaseModel):
                token: str

            def login_schema(api):
                app = api.FastAPI(
                    title="Accounts",
                    generate_unique_id_function=lambda route: (
                        f"{route.tags[0]}-{route.name}"
                    ),
                )

                @app.post("/token", tags=["login"], response_model=Token)
                def login(form: api.security.OAuth2PasswordRequestForm = api.Depends()):  # noqa: B008
                    return {"token": form.username}

                return app.openapi()

            self.assertEqual(login_schema(bessemer), login_schema(fastapi))

    class CORSPolicyTests(unittest.TestCase):
        def test_starlette_cors_keeps_native_credential_policy(self):
            with self.assertRaisesRegex(ValueError, "wildcard"):
                bessemer.App().add_middleware(
                    CORSMiddleware, allow_origins=["*"], allow_credentials=True
                )

        def test_custom_cors_subclass_remains_custom_middleware(self):
            class Custom(CORSMiddleware):
                async def __call__(self, scope, receive, send):
                    scope["state"]["flag"] = True
                    await super().__call__(scope, receive, send)

            app = bessemer.App()
            app.add_middleware(Custom)

            @app.get("/")
            async def read(request: bessemer.Request):
                return request.state.flag

            with TestClient(app) as client:
                self.assertIs(client.get("/").json(), True)
