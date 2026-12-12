"""FastAPI's standalone encoder and Pydantic's JSON-mode values."""

from __future__ import annotations

import dataclasses
import enum
import importlib.util
import unittest

from bessemer.encoders import jsonable_encoder


class EncoderTests(unittest.TestCase):
    def test_sqlalchemy_filter_only_applies_to_string_keys(self):
        key = enum.Enum("_sa_key", {"VALUE": "field"}).VALUE
        self.assertEqual(jsonable_encoder({key: 1, "_sa_state": 2}), {"field": 1})


@unittest.skipUnless(importlib.util.find_spec("pydantic"), "requires Pydantic")
class PydanticEncoderTests(unittest.TestCase):
    def test_masked_values_never_fall_through_to_instance_attributes(self):
        from pydantic import Secret, SecretBytes, SecretStr

        class Token(SecretStr):
            pass

        @dataclasses.dataclass
        class Credentials:
            tokens: list

        tokens = [SecretStr("a"), Token("b"), SecretBytes(b"c"), Secret[int](1234)]
        self.assertEqual(
            jsonable_encoder(Credentials(tokens)), {"tokens": [str(t) for t in tokens]}
        )
        self.assertEqual(
            jsonable_encoder(tokens[1], custom_encoder={SecretStr: lambda _: "custom"}),
            "custom",
        )

    def test_network_and_missing_values(self):
        from pydantic import HttpUrl, NameEmail
        from pydantic_core import PydanticUndefined, Url

        data = [
            HttpUrl("https://example.org"),
            Url("https://example.net"),
            NameEmail("Example", "user@example.org"),
            PydanticUndefined,
        ]
        self.assertEqual(jsonable_encoder(data), [*map(str, data[:3]), None])

    def test_model_dump_is_not_encoded_twice(self):
        from pydantic import BaseModel

        class Item(BaseModel):
            name: str

        self.assertEqual(
            jsonable_encoder(
                [Item(name="pen"), "pen"], custom_encoder={str: str.upper}
            ),
            [{"name": "pen"}, "PEN"],
        )

    @unittest.skipUnless(importlib.util.find_spec("fastapi"), "requires FastAPI")
    def test_fastapi_scalar_and_model_parity(self):
        from fastapi.encoders import jsonable_encoder as reference
        from pydantic import BaseModel, HttpUrl, SecretBytes, SecretStr
        from pydantic_core import PydanticUndefined

        class Item(BaseModel):
            name: str

        class Colour(enum.Enum):
            RED = "red"

        values = [
            Colour.RED,
            SecretStr("a"),
            SecretBytes(b"b"),
            HttpUrl("https://example.org"),
            PydanticUndefined,
            Item(name="pen"),
        ]
        for options in ({}, {"custom_encoder": {str: str.upper}}):
            with self.subTest(options=options):
                self.assertEqual(
                    jsonable_encoder(values, **options), reference(values, **options)
                )
