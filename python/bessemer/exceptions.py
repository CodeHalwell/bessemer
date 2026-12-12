"""Exceptions with the names ``fastapi.exceptions`` uses."""

from __future__ import annotations

from functools import cache

from .request import (
    EndpointContext,
    RequestValidationError,
    ResponseValidationError,
    ValidationException,
)
from .responses import HTTPException
from .websockets import WebSocketDisconnect, WebSocketException


class FastAPIError(RuntimeError, ValueError):
    """Application declaration or runtime error, as in ``fastapi.exceptions``."""


class DependencyScopeError(FastAPIError):
    """A dependency would outlive a resource it depends on."""


class PydanticV1NotSupportedError(FastAPIError):
    """Raised when a Pydantic v1 model is used instead of a v2 model."""


class FastAPIDeprecationWarning(UserWarning):
    """An API feature is deprecated."""


class WebSocketRequestValidationError(RequestValidationError):
    """WebSocket request input validation failed."""


StarletteHTTPException = HTTPException
StarletteWebSocketException = WebSocketException


@cache
def __getattr__(name):
    if name not in {"RequestErrorModel", "WebSocketErrorModel"}:
        raise AttributeError(name)
    from pydantic import create_model

    return create_model(name.removesuffix("ErrorModel"))


__all__ = [
    "DependencyScopeError",
    "EndpointContext",
    "FastAPIDeprecationWarning",
    "FastAPIError",
    "HTTPException",
    "PydanticV1NotSupportedError",
    "RequestValidationError",
    "ResponseValidationError",
    "StarletteHTTPException",
    "StarletteWebSocketException",
    "ValidationException",
    "WebSocketDisconnect",
    "WebSocketException",
    "WebSocketRequestValidationError",
]
