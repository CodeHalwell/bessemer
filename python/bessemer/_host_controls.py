"""External ASGI controls. Refuse configurations that need native enforcement."""

from __future__ import annotations

import re
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse

from .request import Request

_NATIVE = (
    "api_key",
    "jwt",
    "rate_limit",
    "trusted_proxies",
    "metrics_path",
    "metrics_token_env",
    "otel",
    "access_log",
)


def _dispatch(function):
    async def dispatch(original, call_next):
        consumed = False

        async def receive():
            nonlocal consumed
            if consumed:
                return await original.receive()
            consumed = True
            return {"type": "http.request", "body": await original.body()}

        request = Request(scope=original.scope, receive=receive)
        try:
            return await function(request, call_next)
        finally:
            await request.close()

    return dispatch


class BodyTooLarge(Exception):
    pass


def wrap_middleware(app, core, limit):
    for entry in app._host_middleware:
        if isinstance(entry, tuple):
            factory, args, kwargs = entry
            core = factory(core, *args, **kwargs)
        else:
            core = BaseHTTPMiddleware(core, dispatch=_dispatch(entry))

    return _bounded(core, limit) if app._host_middleware else core


def _bounded(core, limit):
    async def bounded(scope, receive, send):
        remaining = limit
        started = False

        async def forward(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        async def read():
            nonlocal remaining
            event = await receive()
            remaining -= len(event.get("body", b""))
            if remaining < 0:
                raise BodyTooLarge
            return event

        if scope["type"] != "http":
            return await core(scope, receive, send)
        try:
            await core(scope, read, forward)
        except BodyTooLarge:
            if started:
                raise
            await JSONResponse({"detail": "Request Entity Too Large"}, 413)(
                scope, receive, send
            )

    return bounded


def configure(app, settings):
    unsupported = [key for key in _NATIVE if settings.get(key)]
    compression = settings.get("compression")
    if compression and compression.get("br"):
        unsupported.append("Brotli")
    if unsupported:
        raise ValueError(f"Use the native Bessemer server for {', '.join(unsupported)}")
    if compression and compression["gzip"]:
        app = GZipMiddleware(
            app,
            minimum_size=compression["min_size"],
            compresslevel=compression.get("gzip_level", 6),
        )
    if settings["cors"] is not None:
        options = dict(settings["cors"])
        app = CORSMiddleware(app, allow_origins=options.pop("origins"), **options)
    if settings["allowed_hosts"] is not None:
        app = TrustedHostMiddleware(
            app, allowed_hosts=settings["allowed_hosts"], www_redirect=False
        )
    return Controls(app, settings)


class Controls:
    def __init__(self, app, settings):
        self.app = app
        self.request_id = settings["request_id"]
        self.security = settings["security_headers"]
        self.origins = (settings["cors"] or {}).get("origins", ())

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket" and not self._allowed(scope):
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id = self._request_id(scope) if self.request_id else None

        async def forward(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if request_id:
                    headers["x-request-id"] = request_id
                if self.security:
                    headers["x-content-type-options"] = "nosniff"
                    headers["x-frame-options"] = "DENY"
                    headers["referrer-policy"] = "no-referrer"
            if message["type"] == "http.response.body" and scope["method"] == "HEAD":
                message = {**message, "body": b""}
            await send(message)

        await self.app(scope, receive, forward)

    def _allowed(self, scope):
        origins = Headers(scope=scope).getlist("origin")
        return not origins or (
            len(origins) == 1 and "*" not in self.origins and origins[0] in self.origins
        )

    @staticmethod
    def _request_id(scope):
        headers = MutableHeaders(scope=scope)
        values = headers.getlist("x-request-id")
        if len(values) == 1 and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", values[0]):
            return values[0]
        headers["x-request-id"] = value = uuid4().hex
        return value
