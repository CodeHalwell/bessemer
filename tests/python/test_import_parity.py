"""Portable application and security imports, verified against FastAPI."""

import inspect
import unittest
from importlib import import_module
from importlib.util import find_spec

import bessemer
from bessemer import security
from bessemer.applications import FastAPI
from bessemer.security.api_key import APIKeyBase, APIKeyHeader
from bessemer.security.base import SecurityBase
from bessemer.security.http import HTTPBase, HTTPBearer
from bessemer.security.oauth2 import OAuth2PasswordBearer
from bessemer.security.open_id_connect_url import OpenIdConnect
from bessemer.security.utils import get_authorization_scheme_param


class ImportParityTests(unittest.TestCase):
    def test_nested_imports_keep_class_identity(self):
        self.assertIs(FastAPI, bessemer.FastAPI)
        self.assertIs(SecurityBase, security.SecurityBase)
        self.assertIs(APIKeyHeader, security.APIKeyHeader)
        self.assertIs(HTTPBearer, security.HTTPBearer)
        self.assertIs(OAuth2PasswordBearer, security.OAuth2PasswordBearer)
        self.assertIs(OpenIdConnect, security.OpenIdConnect)
        self.assertTrue(issubclass(APIKeyHeader, APIKeyBase))
        self.assertTrue(issubclass(HTTPBearer, HTTPBase))
        self.assertTrue(issubclass(HTTPBase, SecurityBase))
        self.assertTrue(issubclass(APIKeyBase, SecurityBase))

    @unittest.skipUnless(find_spec("starlette"), "requires Starlette")
    def test_wsgi_import(self):
        from bessemer.middleware.wsgi import WSGIMiddleware as Middleware
        from starlette.middleware.wsgi import WSGIMiddleware

        self.assertIs(Middleware, WSGIMiddleware)

    def test_scheme_helpers(self):
        self.assertEqual(get_authorization_scheme_param(None), ("", ""))
        self.assertEqual(
            get_authorization_scheme_param("Bearer  token "), ("Bearer", "token")
        )
        scheme = HTTPBase(scheme="custom")
        self.assertEqual(
            scheme.make_authenticate_headers(), {"WWW-Authenticate": "Custom"}
        )
        key = APIKeyBase("header", "X-Key", None, None, False)
        self.assertIsNone(key.check_api_key(""))
        self.assertEqual(key.check_api_key("value"), "value")
        error = key.make_not_authenticated_error()
        self.assertEqual(error.status_code, 401)
        self.assertEqual(error.headers["WWW-Authenticate"], "APIKey")

    @unittest.skipUnless(find_spec("fastapi"), "requires the FastAPI reference")
    def test_public_definitions_match_fastapi(self):
        for path in (
            "applications",
            "security.oauth2",
            "security.http",
            "security.api_key",
            "security.base",
            "security.open_id_connect_url",
            "security.utils",
        ):
            with self.subTest(path=path):
                reference = import_module(f"fastapi.{path}")
                actual = import_module(f"bessemer.{path}")
                names = {
                    name
                    for name, value in vars(reference).items()
                    if not name.startswith("_")
                    and (inspect.isclass(value) or inspect.isfunction(value))
                    and value.__module__ == reference.__name__
                }
                self.assertEqual(set(actual.__all__), names)
                for name in names:
                    self.assertIs(
                        getattr(actual, name),
                        getattr(
                            security if path.startswith("security.") else bessemer, name
                        ),
                    )
