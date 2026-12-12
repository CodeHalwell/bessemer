"""Declarative inputs and dependencies inspected while an application builds."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from .dependencies import DependencyLimit


class _Unset:
    def __repr__(self) -> str:
        return "Undefined"


UNSET = _Unset()


@dataclass(frozen=True)
class Parameter:
    default: Any = UNSET
    default_factory: Callable[[], Any] | None = field(default=None, kw_only=True)
    alias: str | None = None
    validation_alias: str | None = field(default=None, kw_only=True)
    serialization_alias: str | None = field(default=None, kw_only=True)
    description: str | None = None
    ge: int | float | None = None
    gt: int | float | None = None
    le: int | float | None = None
    lt: int | float | None = None
    multiple_of: int | float | None = field(default=None, kw_only=True)
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    strict: bool | None = field(default=None, kw_only=True)
    alias_priority: int | None = field(default=None, kw_only=True)
    max_digits: int | None = field(default=None, kw_only=True)
    decimal_places: int | None = field(default=None, kw_only=True)
    allow_inf_nan: bool | None = field(default=None, kw_only=True)
    fail_fast: bool | None = field(default=None, kw_only=True)
    validate_default: bool | None = field(default=None, kw_only=True)
    union_mode: str | None = field(default=None, kw_only=True)
    discriminator: str | None = field(default=None, kw_only=True)
    deprecated: bool = False
    # OpenAPI-only metadata, as in FastAPI. None of it affects validation.
    title: str | None = None
    examples: list[Any] | None = None
    openapi_examples: dict[str, Any] | None = None
    json_schema_extra: dict[str, Any] | None = None
    include_in_schema: bool = True
    # FastAPI's deprecated spellings: ``regex`` is ``pattern`` and
    # ``example`` is a one-item ``examples``.
    regex: str | None = None
    example: Any = UNSET
    source: ClassVar[str]

    def __post_init__(self) -> None:
        self._check_options()
        self._check_defaults()
        self._check_schema()
        self._check_pattern()

    def _check_options(self) -> None:
        for name in ("strict", "allow_inf_nan", "fail_fast", "validate_default"):
            value = getattr(self, name)
            if value is not None and type(value) is not bool:
                raise TypeError(f"parameter {name} must be a boolean")
        for name in ("max_digits", "decimal_places", "alias_priority"):
            value = getattr(self, name)
            if value is not None and type(value) is not int:
                raise TypeError(f"parameter {name} must be an integer")
        if self.max_digits is not None and self.max_digits < 1:
            raise ValueError("max_digits must be positive")
        if self.decimal_places is not None and self.decimal_places < 0:
            raise ValueError("decimal_places must be nonnegative")
        if self.union_mode not in (None, "smart", "left_to_right"):
            raise ValueError("union_mode must be 'smart' or 'left_to_right'")

    def _check_defaults(self) -> None:
        if self.default_factory is not None:
            if not callable(self.default_factory):
                raise TypeError("parameter default_factory must be callable")
            if self.default is not UNSET:
                raise ValueError("declare default= or default_factory=, not both")
        for alias_option in ("validation_alias", "serialization_alias"):
            alias_value = getattr(self, alias_option)
            if alias_value is not None and not isinstance(alias_value, str):
                raise TypeError(f"parameter {alias_option} must be a string")
        if self.discriminator is not None and not isinstance(self.discriminator, str):
            raise TypeError("parameter discriminator must be a string")

    def _check_schema(self) -> None:
        if self.example is not UNSET:
            if self.examples is not None:
                raise ValueError("declare examples= or example=, not both")
            object.__setattr__(self, "examples", [self.example])
            object.__setattr__(self, "example", UNSET)
        if self.title is not None and not isinstance(self.title, str):
            raise TypeError("parameter title must be a string")
        if self.examples is not None and not isinstance(self.examples, list):
            raise TypeError("parameter examples must be a list")
        for option in ("openapi_examples", "json_schema_extra"):
            value = getattr(self, option)
            if value is not None and not isinstance(value, dict):
                raise TypeError(f"parameter {option} must be a dict")
        if type(self.include_in_schema) is not bool:
            raise TypeError("parameter include_in_schema must be a boolean")

    def _check_pattern(self) -> None:
        pattern = self.pattern
        if self.regex is not None:
            if pattern is not None:
                raise ValueError("declare a pattern with pattern= or regex=, not both")
            pattern = self.regex
        if isinstance(pattern, re.Pattern):
            # Only the source string reaches the validator, so flags would be
            # lost; refuse them rather than validate differently.
            if not isinstance(pattern.pattern, str) or pattern.flags != re.UNICODE:
                raise ValueError(
                    "a compiled pattern must be a str pattern without flags;"
                    " use inline flags such as (?i) instead"
                )
            pattern = pattern.pattern
        object.__setattr__(self, "pattern", pattern)
        object.__setattr__(self, "regex", None)


@dataclass(frozen=True)
class Path(Parameter):
    source: ClassVar[str] = "path"


@dataclass(frozen=True)
class Query(Parameter):
    source: ClassVar[str] = "query"


@dataclass(frozen=True)
class Header(Parameter):
    convert_underscores: bool = True
    source: ClassVar[str] = "header"


@dataclass(frozen=True)
class Cookie(Parameter):
    source: ClassVar[str] = "cookie"


@dataclass(frozen=True)
class Body(Parameter):
    embed: bool = False
    media_type: str = "application/json"
    source: ClassVar[str] = "body"

    def __post_init__(self) -> None:
        super().__post_init__()
        media = self.media_type
        if not isinstance(media, str) or not (
            media == "application/json"
            or (media.startswith("application/") and media.endswith("+json"))
        ):
            raise ValueError(
                "Body media_type must be application/json or an application/*+json type"
            )


# The form encodings the server parses; documentation follows the choice.
_FORM_MEDIA_TYPES = frozenset(
    {"application/x-www-form-urlencoded", "multipart/form-data"}
)


@dataclass(frozen=True)
class Form(Parameter):
    """A field of an urlencoded or multipart form body."""

    media_type: str = "application/x-www-form-urlencoded"
    source: ClassVar[str] = "form"

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.media_type not in _FORM_MEDIA_TYPES:
            raise ValueError(
                "Form media_type must be application/x-www-form-urlencoded"
                " or multipart/form-data"
            )


@dataclass(frozen=True)
class File(Parameter):
    """A file part of a multipart form body (``UploadFile`` or ``bytes``)."""

    media_type: str = "multipart/form-data"
    source: ClassVar[str] = "file"

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.media_type != "multipart/form-data":
            raise ValueError("File media_type must be multipart/form-data")


@dataclass(frozen=True)
class Depends:
    dependency: Callable[..., Any] | None = None
    use_cache: bool = True
    scope: str | None = None
    max_concurrency: int | None = field(default=None, kw_only=True)
    _concurrency: DependencyLimit | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if self.dependency is not None and not callable(self.dependency):
            raise TypeError("Depends expects a callable dependency")
        if type(self.use_cache) is not bool:
            raise TypeError("Depends use_cache must be a boolean")
        if self.scope not in {None, "function", "request", "app"}:
            raise ValueError("Depends scope must be 'request', 'function' or 'app'")
        if self.scope == "app" and not self.use_cache:
            raise ValueError("application-scoped dependencies must use caching")
        if self.max_concurrency is None:
            object.__setattr__(self, "_concurrency", None)
        elif type(self.max_concurrency) is not int or self.max_concurrency < 1:
            raise ValueError("max_concurrency must be a positive integer or None")
        elif self.scope == "app":
            raise ValueError(
                "application-scoped dependencies cannot set max_concurrency"
            )
        elif (
            self._concurrency is None
            or self._concurrency.maximum != self.max_concurrency
        ):
            object.__setattr__(
                self, "_concurrency", DependencyLimit(self.max_concurrency)
            )


@dataclass(frozen=True)
class Security(Depends):
    """A dependency that also requires OAuth2 scopes.

    The scopes add to those of every ``Security`` above it in the graph, and
    the dependency (or anything it depends on) can read the accumulated list
    by asking for ``SecurityScopes``. The security schemes it reaches list
    them in their OpenAPI requirement.
    """

    scopes: Sequence[str] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        super().__post_init__()
        if isinstance(self.scopes, str) or not isinstance(self.scopes, Sequence):
            raise TypeError("Security scopes must be a sequence of strings")
        scopes = tuple(self.scopes)
        if any(not isinstance(scope, str) or not scope for scope in scopes):
            raise TypeError("Security scopes must be nonempty strings")
        object.__setattr__(self, "scopes", scopes)


__all__ = [
    "Body",
    "Cookie",
    "Depends",
    "File",
    "Form",
    "Header",
    "Path",
    "Query",
    "Security",
]
