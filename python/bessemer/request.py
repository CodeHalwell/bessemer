"""Compatibility request context and request-scoped background work."""

from __future__ import annotations

import asyncio
import contextvars
import io
import json
import math
import os
import re
from collections.abc import Callable, Coroutine, Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import Any, TypedDict
from urllib.parse import parse_qsl

from .background import BackgroundTask
from .datastructures import URL, Address, FormData, QueryParams, State
from .responses import HTTPException

try:
    from ._native import _parse_json as _native_parse_json
except ImportError:
    _native_parse_json = None
try:
    from ._native import RequestHead as _RequestHead
except ImportError:  # Source-only use without the extension.
    _RequestHead = None


class EndpointContext(TypedDict, total=False):
    function: str
    path: str
    file: str
    line: int


class ValidationException(ValueError):
    """Validation details exposed to the application's exception handlers."""

    def __init__(
        self,
        errors: Sequence[Any] | None = None,
        *,
        details: Sequence[Any] | None = None,
        body: Any = None,
        endpoint_ctx: EndpointContext | None = None,
    ) -> None:
        if (details is None) == (errors is None):
            raise TypeError("provide either errors or details")
        self.details = list(errors if errors is not None else details)
        super().__init__(self.details)
        self.body = body
        self._set_context(endpoint_ctx)

    def _set_context(self, endpoint_ctx: EndpointContext | None) -> None:
        self.endpoint_ctx = endpoint_ctx
        context = endpoint_ctx or {}
        self.endpoint_function = context.get("function")
        self.endpoint_path = context.get("path")
        self.endpoint_file = context.get("file")
        self.endpoint_line = context.get("line")

    def errors(self) -> list[dict[str, Any]]:
        return self.details

    def __str__(self) -> str:
        count = len(self.details)
        lines = [f"{count} validation error{'s' if count != 1 else ''}:"]
        lines.extend(f"  {entry}" for entry in self.details)
        if self.endpoint_file and self.endpoint_line and self.endpoint_function:
            lines.append(
                f'\n  File "{self.endpoint_file}", line {self.endpoint_line}, in {self.endpoint_function}'
            )
            if self.endpoint_path:
                lines.append(f"    {self.endpoint_path}")
        elif self.endpoint_path:
            lines.append(f"\n  Endpoint: {self.endpoint_path}")
        return "\n".join(lines).rstrip()


class RequestValidationError(ValidationException):
    """Request inputs or a raw JSON body failed validation."""


class ResponseValidationError(ValidationException):
    """A handler's return value failed response-model validation."""


class RequestHeaders(Mapping[str, str]):
    def __init__(self, values=None, *, headers=None, raw=None, scope=None) -> None:
        if sum(item is not None for item in (values, headers, raw, scope)) > 1:
            raise TypeError("provide one source for headers")
        if scope is not None:
            raw = scope["headers"] = list(scope["headers"])
        if raw is not None:
            self._items = tuple(
                (key.decode("latin-1").lower(), value.decode("latin-1"))
                for key, value in raw
            )
            return
        if values is None:
            values = headers if headers is not None else ()
        if isinstance(values, RequestHeaders):
            self._items = values._items
            return
        self._items = self._pairs(values)

    @staticmethod
    def _pairs(values):
        # The native request metadata is a list of pairs: skip the ABC check.
        kind = type(values)
        pairs = (
            values
            if kind is list or kind is tuple
            else values.items()
            if isinstance(values, Mapping)
            else values
        )
        return tuple((str(name).lower(), str(value)) for name, value in pairs)

    @property
    def raw(self) -> list[tuple[bytes, bytes]]:
        return [(k.encode("latin-1"), v.encode("latin-1")) for k, v in self._items]

    @classmethod
    def _native(cls, items: tuple[tuple[str, str], ...]) -> RequestHeaders:
        """Headers over native pairs, whose names are already lowercase."""
        self = cls.__new__(cls)
        self._items = items
        return self

    def __getitem__(self, name: str) -> str:
        lowered = name.lower()
        for key, value in reversed(self._items):
            if key == lowered:
                return value
        raise KeyError(name)

    def get(self, name: str, default: Any = None) -> Any:
        # As Mapping.get, without raising and catching KeyError for a miss.
        lowered = name.lower()
        for key, value in reversed(self._items):
            if key == lowered:
                return value
        return default

    def __contains__(self, name: object) -> bool:
        lowered = name.lower()  # type: ignore[attr-defined]
        for key, _ in self._items:
            if key == lowered:
                return True
        return False

    def __iter__(self) -> Iterator[str]:
        return iter(dict(self._items))

    def __len__(self) -> int:
        return len(dict(self._items))

    def getlist(self, name: str) -> list[str]:
        return [value for key, value in self._items if key == name.lower()]


_EMPTY_HEADERS = RequestHeaders()
_EMPTY_QUERY = QueryParams()
_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})


if hasattr(os, "pread"):

    def _pread(source: io.FileIO, count: int, offset: int) -> bytes:
        return os.pread(source.fileno(), count, offset)

else:  # Windows: each _SpooledPart owns its source, so seeking it is safe.

    def _pread(source: io.FileIO, count: int, offset: int) -> bytes:
        source.seek(offset)
        return source.read(count)


class _SpooledPart(io.RawIOBase):
    """A read-only window onto one file part of a spooled request body."""

    def __init__(self, source: io.FileIO, offset: int, size: int) -> None:
        self._source = source
        self._offset = offset
        self._size = size
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        view = memoryview(buffer).cast("B")
        count = min(len(view), self._size - self._position)
        if count <= 0:
            return 0
        data = _pread(self._source, count, self._offset + self._position)
        view[: len(data)] = data
        self._position += len(data)
        return len(data)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self._size}
        if whence not in base:
            raise ValueError(f"invalid whence ({whence})")
        position = base[whence] + offset
        if position < 0:
            raise ValueError(f"negative seek position {position}")
        self._position = position
        return position

    def tell(self) -> int:
        return self._position

    def close(self) -> None:
        if not self.closed:
            # Lets go of this part's share of the request's spool file.
            self._source.close()
        super().close()


class UploadFile:
    """A file from a ``multipart/form-data`` request.

    The server has already received and size-checked the whole body. Usually
    the contents are in memory and ``file`` is a ``BytesIO`` over them; with
    ``max_upload_size`` set, a body too large for memory is spooled to an
    unlinked temporary file and ``file`` is a read-only binary reader over
    this part of it. The async methods mirror FastAPI's ``UploadFile`` so
    handlers port unchanged.
    """

    __slots__ = ("content_type", "file", "filename", "headers", "size")

    def __init__(
        self,
        source: Any = None,
        content_type: str | None = None,
        headers: Mapping[str, str] | None = None,
        data: bytes = b"",
        *,
        file: Any = None,
        filename: str | None = None,
        size: int | None = None,
    ) -> None:
        if isinstance(source, str):
            if filename is not None:
                raise TypeError("duplicate filename")
            filename = source
        elif source is not None:
            if file is not None:
                raise TypeError("duplicate file")
            file = source
        self.filename = filename
        self.headers = RequestHeaders(headers)
        self.content_type = (
            content_type
            if content_type is not None
            else self.headers.get("content-type")
        )
        self.file = io.BytesIO(data) if file is None else file
        self.size = len(data) if size is None and file is None else size

    async def read(self, size: int = -1) -> bytes:
        if isinstance(self.file, io.BytesIO):
            return self.file.read(size)
        return await _off_loop(self.file.read, size)

    async def seek(self, offset: int) -> None:
        if isinstance(self.file, io.BytesIO):
            self.file.seek(offset)
        else:
            await _off_loop(self.file.seek, offset)

    async def write(self, data: bytes) -> None:
        if not self.file.writable():
            raise io.UnsupportedOperation(
                "a spooled upload is read-only; copy it to write to it"
            )
        if isinstance(self.file, io.BytesIO):
            self.file.write(data)
        else:
            await _off_loop(self.file.write, data)
        if self.size is not None:
            self.size += len(data)

    async def close(self) -> None:
        if isinstance(self.file, io.BytesIO):
            self.file.close()
        else:
            await _off_loop(self.file.close)

    def __repr__(self) -> str:
        return (
            f"UploadFile(filename={self.filename!r}, "
            f"content_type={self.content_type!r}, size={self.size})"
        )


async def _off_loop(function: Callable[..., Any], *args: Any) -> Any:
    """Run blocking spool-file I/O on the loop's executor.

    A cancelled caller still waits for the call to finish, so the request (and
    its capacity) is not released while a thread is reading its file.
    """
    work = asyncio.get_running_loop().run_in_executor(None, function, *args)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
        raise


def _upload(value: Any) -> UploadFile:
    if isinstance(value, UploadFile):
        return value
    if "spooled" in value:
        size = value["size"]
        reader = io.BufferedReader(
            _SpooledPart(value["spooled"], value["offset"], size), 65536
        )
        return UploadFile(
            value["filename"],
            value["content_type"],
            dict(value["headers"]),
            file=reader,
            size=size,
        )
    return UploadFile(
        value["filename"], value["content_type"], dict(value["headers"]), value["data"]
    )


class BackgroundTasks:
    """Tasks run after the response has been delivered, in the order added,
    while the request's dependencies are still open.

    Queuing a task moves the cleanup of the request's ``yield`` dependencies
    after the tasks, so after delivery too: a cleanup failure is then logged
    and cannot change the response. The request keeps its capacity slot until
    both have finished, and the tasks do not run when the response could not
    be sent. Work requiring durable delivery belongs in an external task queue.
    """

    def __init__(self, tasks: Sequence[BackgroundTask] | None = None) -> None:
        self._tasks: list[BackgroundTask] = [] if tasks is None else list(tasks)
        if tasks is not None and not all(
            isinstance(t, BackgroundTask) for t in self._tasks
        ):
            raise TypeError("tasks must contain BackgroundTask instances")

    @property
    def tasks(self) -> list[BackgroundTask]:
        return self._tasks

    async def __call__(self) -> None:
        for task in self._tasks:
            await task()

    def add_task(
        self, function: Callable[..., Any] | None = None, *args, **kwargs
    ) -> None:
        if function is None:
            function = kwargs.pop("func", None)
        self._tasks.append(BackgroundTask(function, *args, **kwargs))


def _native_headers(head) -> RequestHeaders:
    items = head.headers()
    return RequestHeaders._native(items) if items else _EMPTY_HEADERS


def _native_mapping(values) -> Mapping[str, str]:
    return MappingProxyType(values) if values else _EMPTY_MAPPING


# How each lazily converted attribute of a native request is made.
_NATIVE_PARTS: dict[str, Callable[[Any], Any]] = {
    "http_version": lambda head: head.http_version(),
    "headers": _native_headers,
    "path_params": lambda head: _native_mapping(head.path_params()),
    "_cookies": lambda head: _native_mapping(head.cookies()),
    "_body": lambda head: head.body(),
    "_spooled": lambda head: head.spooled(),
    "_client": lambda head: head.client(),
    "client_certificate": lambda head: head.client_certificate(),
}


class ClientDisconnect(Exception):
    """The ASGI peer disconnected before the request body was complete."""


class HTTPConnection(Mapping[str, Any]):
    """The ASGI scope shared by HTTP requests and WebSocket connections."""

    __eq__ = object.__eq__
    __hash__ = object.__hash__

    def __init__(self, scope, receive=None):
        self.scope = scope
        self._connection = Request(scope=scope, receive=receive)

    def __getattr__(self, key):
        if key.startswith("_"):
            raise AttributeError(key)
        return getattr(self._connection, key)

    def __getitem__(self, key: str) -> Any:
        return self.scope[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.scope)

    def __len__(self) -> int:
        return len(self.scope)

    @property
    def session(self) -> dict[str, Any]:
        """The session dictionary that ``SessionMiddleware`` provides."""
        scope = self.scope
        if "session" not in scope:
            raise AssertionError(
                "SessionMiddleware must be installed to access request.session"
            )
        return scope["session"]

    @property
    def auth(self) -> Any:
        """The credentials that ``AuthenticationMiddleware`` provides."""
        scope = self.scope
        if "auth" not in scope:
            raise AssertionError(
                "AuthenticationMiddleware must be installed to access request.auth"
            )
        return scope["auth"]

    @property
    def user(self) -> Any:
        """The user that ``AuthenticationMiddleware`` provides."""
        scope = self.scope
        if "user" not in scope:
            raise AssertionError(
                "AuthenticationMiddleware must be installed to access request.user"
            )
        return scope["user"]


class _FormContext(Coroutine[Any, Any, FormData]):
    def __init__(self, coroutine):
        self.coroutine = coroutine

    def __await__(self):
        return self.coroutine.__await__()

    def send(self, value):
        return self.coroutine.send(value)

    def throw(self, *args):
        return self.coroutine.throw(*args)

    def close(self):
        self.coroutine.close()

    async def __aenter__(self):
        self.data = await self
        return self.data

    async def __aexit__(self, *exc):
        await self.data.close()


class Request(HTTPConnection):
    """A buffered view of the admitted HTTP request."""

    def __init__(
        self,
        metadata: Mapping[str, Any] | None = None,
        receive=None,
        send=None,
        *,
        scope=None,
        app=None,
    ) -> None:
        if scope is not None:
            if metadata is not None:
                raise TypeError("provide scope or metadata")
            metadata = scope
        if isinstance(metadata, dict) and metadata.get("type") in ("http", "websocket"):
            self._init_scope(metadata, receive, send)
            return
        if _RequestHead is not None and type(metadata) is _RequestHead:
            # The native server's metadata: the rest of it (headers, body,
            # cookies, ...) is converted on first use, in __getattr__.
            (
                self.method,
                self.path,
                self.scheme,
                query_string,
                self.request_id,
            ) = metadata.fields()
            self.query_string = query_string
            self._query_params = None if query_string else _EMPTY_QUERY
            self.app = app
            self._state = None
            self.traceparent = None
            self._head = metadata
            return
        self._init_metadata({} if metadata is None else metadata, app)

    def _init_metadata(self, metadata: Mapping[str, Any], app) -> None:
        get = metadata.get
        self.method = get("method", "GET")
        self.http_version = get("http_version", "1.1")
        self.path = get("path", "/")
        self.scheme = get("scheme", "http")
        query_string = get("query_string", "")
        if isinstance(query_string, bytes):
            query_string = query_string.decode("ascii", errors="replace")
        self.query_string = query_string
        # Empty read-only views are immutable and safe to share across requests.
        headers = get("headers", ())
        self.headers = RequestHeaders(headers) if headers else _EMPTY_HEADERS
        self.request_id = get("request_id") or self.headers.get("x-request-id")
        # Parsed on first use: most handlers bind query values natively.
        self._query_params = None if query_string else _EMPTY_QUERY
        path_params = get("path_params")
        self.path_params = (
            MappingProxyType(dict(path_params)) if path_params else _EMPTY_MAPPING
        )
        self._client = get("client")
        # The verified TLS client certificate (leaf, DER), under mutual TLS.
        self.client_certificate = get("client_certificate")
        self.app = app
        self._state = None
        body = get("body", b"")
        self._body = body if type(body) is bytes else bytes(body)
        # A multipart body spooled to disk reaches the handler as UploadFiles.
        self._spooled = bool(get("body_spooled"))
        # The W3C traceparent of this request's span, under App(otel=...).
        self.traceparent = None
        cookies = get("cookies")
        if cookies:
            self._cookies = MappingProxyType(dict(cookies))
        else:
            # Native metadata always carries the parsed cookies, usually none.
            self._cookies = _EMPTY_MAPPING if "cookies" in metadata else None

    def _init_scope(self, scope, receive, send):
        metadata = dict(scope)
        del metadata["type"]
        metadata["headers"] = RequestHeaders(raw=scope.get("headers", ()))
        metadata.setdefault("scheme", "ws" if scope["type"] == "websocket" else "http")
        client = scope.get("client")
        if client is not None:
            metadata["client"] = Address(*client)
        self._init_metadata(metadata, scope.get("app"))
        self._scope = scope
        self._state = State(scope.setdefault("state", {}))
        self._receive = receive
        self._send = send
        self._scope_body_pending = "body" not in scope
        self._stream_consumed = False

    async def send_push_promise(self, path: str) -> None:
        if "http.response.push" not in self.scope.get("extensions", {}):
            return
        allowed = {
            b"accept",
            b"accept-encoding",
            b"accept-language",
            b"cache-control",
            b"user-agent",
        }
        headers = [(k, v) for k, v in self.headers.raw if k in allowed]
        await self._send(
            {"type": "http.response.push", "path": path, "headers": headers}
        )

    def __getattr__(self, name: str) -> Any:
        # Only reached for an attribute the instance does not have: the parts
        # of a native request not converted yet.
        head = self.__dict__.get("_head")
        if head is None or name not in _NATIVE_PARTS:
            raise AttributeError(
                f"{type(self).__name__!r} object has no attribute {name!r}"
            )
        value = _NATIVE_PARTS[name](head)
        setattr(self, name, value)
        return value

    _default_getattr = __getattr__

    @classmethod
    def _bare(cls, method: str, path: str, app=None) -> Request:
        """A request with no metadata, as ``Request({"method", "path"})`` builds.

        Routes that need no request metadata take this on every call, so it
        sets the same attributes directly and shares the immutable empty views.
        """
        self = cls.__new__(cls)
        self.method = method
        self.http_version = "1.1"
        self.path = path
        self.scheme = "http"
        self.query_string = ""
        self.headers = _EMPTY_HEADERS
        self.request_id = None
        self._query_params = _EMPTY_QUERY
        self.path_params = _EMPTY_MAPPING
        self._client = None
        self.client_certificate = None
        self.app = app
        self._state = None
        self._body = b""
        self._spooled = False
        self.traceparent = None
        self._cookies = None
        return self

    @property
    def state(self) -> State:
        """Per-request state, created on first use.

        When the lifespan yielded a mapping, it starts as a shallow copy of
        it, as in Starlette: ``request.state.db`` is the lifespan's object,
        while attributes set here stay with this request. ``state.__dict__``
        is the plain dict backing the namespace (an ASGI ``scope["state"]``
        can share it).
        """
        state = self._state
        if state is None:
            state = self._state = State()
            initial = getattr(self.app, "_lifespan_state", None)
            if initial:
                state.__dict__.update(initial)
        return state

    @state.setter
    def state(self, value) -> None:
        self._state = value

    @property
    def query_params(self) -> QueryParams:
        """The query string's parameters. Indexing gives a repeated key's
        last value; ``getlist`` gives them all, as in FastAPI.
        """
        params = self._query_params
        if params is None:
            params = self._query_params = QueryParams(self.query_string)
        return params

    @property
    def client(self) -> Address | None:
        """The peer's IP address, with ``.host`` as in FastAPI."""
        client = self._client
        return (
            client if client is None or isinstance(client, Address) else Address(client)
        )

    @property
    def url(self) -> URL:
        host = self._url_host()
        return URL(
            f"{self.scheme}://{host}{self.path}"
            + (f"?{self.query_string}" if self.query_string else "")
        )

    @property
    def base_url(self) -> URL:
        host = self._url_host()
        root = self._root_path()
        if "_scope_body_pending" in self.__dict__:
            root = self.scope.get(
                "app_root_path", self.scope.get("root_path", "")
            ).rstrip("/")
        return URL(f"{self.scheme}://{host}{root}/")

    def _root_path(self):
        if "_scope_body_pending" in self.__dict__:
            return self.scope.get("root_path", "").rstrip("/")
        return (
            self.__dict__.get("_testclient_root", "")
            + getattr(self.app, "_mount_prefix", lambda: "")()
        )

    def _url_host(self):
        if (
            type(self) is Request
            and Request.__getattribute__ is object.__getattribute__
            and Request.__getattr__ is Request._default_getattr
            and "headers" not in Request.__dict__
        ):
            values = self.__dict__
            if "headers" not in values:
                head = values.get("_head")
                if type(head) is _RequestHead:
                    return head.host()
        if "_scope_body_pending" in self.__dict__ and "host" not in self.headers:
            return self._scope_host()
        return self.headers.get("host", "localhost")

    def _scope_host(self):
        server = self.scope.get("server")
        if not server:
            return self.headers.get("host", "localhost")
        host, port = server
        default = 443 if self.scheme in ("https", "wss") else 80
        return host if port == default else f"{host}:{port}"

    @property
    def path_info(self) -> str:
        return self.path

    def url_for(self, name: str, /, **path_params: Any) -> URL:
        """Return the absolute URL of the route called ``name``."""
        if self.app is None:
            raise RuntimeError("url_for requires a request bound to an application")
        path, kind = self.app._url_path_and_kind(name, path_params)
        # A mounted app's routes are served under its mount prefixes.
        path = self._root_path() + path
        # The destination's protocol picks the scheme, keeping the caller's
        # security: an HTTP page links to ws(s):// sockets and back.
        secure = self.scheme in ("https", "wss")
        if kind == "websocket":
            scheme = "wss" if secure else "ws"
        else:
            scheme = "https" if secure else "http"
        return URL(f"{scheme}://{self._url_host()}{path}")

    @property
    def cookies(self) -> Mapping[str, str]:
        if self._cookies is not None:
            return self._cookies
        from http.cookies import CookieError, SimpleCookie

        cookies: SimpleCookie[str] = SimpleCookie()
        try:
            cookies.load("; ".join(self.headers.getlist("cookie")))
        except CookieError:
            return MappingProxyType({})
        return MappingProxyType({key: morsel.value for key, morsel in cookies.items()})

    async def body(self) -> bytes:
        if self._spooled:
            raise RuntimeError(
                "this request's multipart body was spooled to disk; read it"
                " through its UploadFile parameters"
            )
        if self.__dict__.get("_scope_body_pending"):
            self._body = b"".join([chunk async for chunk in self.stream()])
            self._scope_body_pending = False
        return self._body

    def _body_chunk(self, message):
        if message["type"] == "http.disconnect":
            self._disconnected = True
            raise ClientDisconnect
        if message["type"] == "http.request":
            self._stream_consumed = not message.get("more_body", False)
            return message.get("body", b"")
        return b""

    async def stream(self):
        """Yield the body, then ``b""``, like Starlette's ``request.stream()``.

        The body is already buffered (and size checked) by the server.
        """
        if self.__dict__.get("_scope_body_pending"):
            if self._stream_consumed:
                raise RuntimeError("Stream consumed")
            while not self._stream_consumed:
                if data := self._body_chunk(await self.receive()):
                    yield data
            yield b""
            return
        body = await self.body()
        if body:
            yield body
        yield b""

    def form(
        self,
        *,
        max_files: float = 1000,
        max_fields: float = 1000,
        max_part_size: int | None = None,
    ) -> _FormContext:
        """Read a buffered form with await or close its files with async with."""
        return _FormContext(self._get_form(max_files, max_fields, max_part_size))

    async def _get_form(self, max_files, max_fields, max_part_size) -> FormData:
        if "_form" not in self.__dict__:
            data = await self._parse_form(max_files, max_fields, max_part_size)
            self.__dict__.setdefault("_form", data)
        return self._form

    async def _parse_form(self, max_files, max_fields, max_part_size) -> FormData:
        content_type = self.headers.get("content-type", "")
        media = content_type.split(";", 1)[0].strip().lower()
        if media == "application/x-www-form-urlencoded":
            body = await self.body()
            try:
                fields = parse_qsl(
                    body.decode("latin-1"),
                    keep_blank_values=True,
                    max_num_fields=_MAX_FORM_PARTS,
                )
            except ValueError as error:
                raise HTTPException(400, "Too many form fields") from error
            if len(fields) > max_fields:
                raise HTTPException(400, "Too many form fields")
            if max_part_size is not None and any(
                len(pair) - (b"=" in pair) > max_part_size for pair in body.split(b"&")
            ):
                raise HTTPException(400, "Form field too large")
            return FormData(fields)
        if media == "multipart/form-data":
            from .concurrency import run_in_threadpool

            return await run_in_threadpool(
                _multipart_form,
                content_type,
                await self.body(),
                max_files,
                max_fields,
                max_part_size,
            )
        return FormData()

    async def close(self) -> None:
        if "_form" in self.__dict__:
            await self._form.close()

    def _find_invocation(self):
        invocation = self.__dict__.get("_invocation")
        if invocation is None:
            task = asyncio.current_task()
            if task is not None:
                coro = task.get_coro()
                if hasattr(coro, "_watch_disconnect"):
                    invocation = coro
        return invocation

    @property
    def _disconnected(self) -> bool:
        if self.__dict__.get("_disconnected", False):
            return True
        invocation = self._find_invocation()
        return bool(invocation is not None and invocation._disconnected)

    @_disconnected.setter
    def _disconnected(self, value: bool) -> None:
        self.__dict__["_disconnected"] = bool(value)

    async def receive(self) -> dict[str, Any]:
        """Return the next ASGI request message (``http.request`` then ``http.disconnect``)."""
        custom = self.__dict__.get("_receive")
        if custom is not None:
            return await custom()
        if (
            "_scope_body_pending" in self.__dict__
            and "_invocation" not in self.__dict__
        ):
            raise RuntimeError("Receive channel has not been made available")
        if not self.__dict__.get("_received_body", False):
            self._received_body = True
            invocation = self._find_invocation()
            if invocation is not None:
                invocation._watch_disconnect()
            body = await self.body()
            return {"type": "http.request", "body": body, "more_body": False}
        if self.__dict__.get("_disconnected", False):
            await asyncio.sleep(0)
            return {"type": "http.disconnect"}
        invocation = self._find_invocation()
        if invocation is not None:
            waiter = invocation._wait_disconnect()
            if waiter is not None:
                await waiter
            else:
                await asyncio.sleep(0)
            self._disconnected = True
            return {"type": "http.disconnect"}
        await asyncio.Future()
        return {"type": "http.disconnect"}

    async def is_disconnected(self) -> bool:
        """Return ``True`` when the client has disconnected."""
        if self.__dict__.get("_disconnected", False):
            await asyncio.sleep(0)
            return True
        invocation = self._find_invocation()
        if invocation is not None:
            if invocation._watch_disconnect():
                self._disconnected = True
                return True
            await asyncio.sleep(0)
            if invocation._disconnected:
                self._disconnected = True
                return True
        return bool(self.__dict__.get("_disconnected", False))

    @property
    def scope(self) -> dict[str, Any]:
        """The request's ASGI ``http`` scope.

        Under ASGI middleware it is the scope the middleware passed on, with
        whatever it added (``session``, ``user``, ``auth``). Otherwise it is
        built from the request on first use.
        """
        scope = self.__dict__.get("_scope")
        if scope is None:
            from ._asgi import build_scope

            scope = self._scope = build_scope(self)
        return scope

    async def json(self) -> Any:
        """Parse with the installed runtime's JSON contract and safe 422 errors."""
        try:
            if "_json" not in self.__dict__:
                if self.__dict__.get("_scope_body_pending"):
                    await self.body()
                self._json = (
                    _native_parse_json(self._body)
                    if _native_parse_json is not None
                    else self._json_fallback()
                )
            return self._json
        except (ValueError, RecursionError) as error:
            raise RequestValidationError(
                [{"type": "json_invalid", "loc": ["body"], "msg": "Invalid JSON body"}]
            ) from error

    def _json_fallback(self) -> Any:
        # Source-only use without the extension validates retained depth and all
        # original Unicode/numeric values. Native qualification is authoritative,
        # including depth of overwritten duplicate fields.
        def valid_unicode(value):
            # Objects are checked by object_pairs before duplicate keys collapse.
            # Walk arrays lazily so validation needs only depth-sized state.
            pending = [iter((value,))]
            while pending:
                try:
                    item = next(pending[-1])
                except StopIteration:
                    pending.pop()
                    continue
                if isinstance(item, str):
                    try:
                        item.encode("utf-8")
                    except UnicodeEncodeError as error:
                        raise ValueError(
                            "JSON strings must contain valid Unicode scalar values"
                        ) from error
                elif isinstance(item, list):
                    pending.append(iter(item))

        def object_pairs(pairs):
            result = {}
            for key, value in pairs:
                valid_unicode(key)
                valid_unicode(value)
                result[key] = value
            return result

        def invalid_constant(value):
            raise ValueError(f"invalid JSON constant: {value}")

        def finite_float(value):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(
                    "JSON floating-point value exceeds the supported range"
                )
            return number

        def bounded_integer(value):
            if len(value.lstrip("-")) > 4096:
                raise ValueError(
                    "JSON integers may contain at most 4096 decimal digits"
                )
            return int(value)

        value = json.loads(
            self._body.decode("utf-8"),
            parse_constant=invalid_constant,
            parse_float=finite_float,
            parse_int=bounded_integer,
            object_pairs_hook=object_pairs,
        )
        valid_unicode(value)
        pending = [(iter((value,)), 0)]
        while pending:
            items, depth = pending[-1]
            try:
                item = next(items)
            except StopIteration:
                pending.pop()
                continue
            if depth > 64:
                raise ValueError("JSON nesting exceeds 64 levels")
            if isinstance(item, dict):
                pending.append((iter(item.values()), depth + 1))
            elif isinstance(item, list):
                pending.append((iter(item), depth + 1))
        return value


# The native form parser's limits (src/forms.rs), which match Starlette's.
_MAX_FORM_PARTS = 1000
_MAX_PART_HEADER_BYTES = 8192
_MAX_PART_HEADERS = 16


def _multipart_parts(content_type: str, body: bytes) -> list[tuple[bytes, bytes]]:
    """Split a multipart body into (header block, payload) pairs.

    The grammar and limits are the native parser's (src/forms.rs): CRLF line
    endings, delimiters only at the start of a line (RFC 2046), at most
    1,000 parts and 8 KiB of headers per part. Anything else is a 400.
    """
    from email.message import Message

    header = Message()
    header["content-type"] = content_type
    boundary = header.get_param("boundary")
    if not isinstance(boundary, str) or not boundary:
        raise HTTPException(400, "Missing multipart boundary")
    data = b"\r\n" + body
    delimiter = b"\r\n--" + boundary.encode("latin-1")
    parts: list[tuple[bytes, bytes]] = []
    current: int | None = None  # Where the open part's headers start.
    position = data.find(delimiter)
    while position != -1:
        after = position + len(delimiter)
        closing = data[after : after + 2] == b"--"
        if not closing and data[after : after + 1] not in (b"\r", b" ", b"\t"):
            # "--boundary" inside a payload is content.
            position = data.find(delimiter, after)
            continue
        if current is not None:
            parts.append(_multipart_part(data, current, position))
        if closing:
            return parts
        line_end = data.find(b"\r\n", after)
        if line_end == -1 or data[after:line_end].strip(b" \t"):
            break
        if len(parts) == _MAX_FORM_PARTS:
            raise HTTPException(
                400, f"Too many form parts; the limit is {_MAX_FORM_PARTS}"
            )
        current = line_end + 2
        position = data.find(delimiter, current)
    raise HTTPException(400, "Invalid multipart body")


def _multipart_part(data: bytes, start: int, end: int) -> tuple[bytes, bytes]:
    if data.startswith(b"\r\n", start):
        return b"", data[start + 2 : end]
    header_end = data.find(
        b"\r\n\r\n", start, min(end, start + _MAX_PART_HEADER_BYTES + 4)
    )
    if header_end == -1:
        raise HTTPException(400, "Multipart part headers are too large")
    return data[start:header_end], data[header_end + 4 : end]


# The grammar of a part's headers is the native parser's (src/forms.rs `part`,
# `parse_disposition`, `parameter_value` and `decode_extended`), so that
# `request.form()` and `Form()`/`File()` parameters always see the same parts:
#
# - The header block is UTF-8, split on CRLF into at most 16 lines. Each line is
#   `name:value`; the name is printable ASCII without `:` (no surrounding
#   space), the value holds no CR, LF or NUL and is trimmed of Unicode white
#   space as Rust's `str::trim` does.
# - At most one Content-Disposition and one Content-Type; Content-Disposition
#   is required and other headers are kept but not interpreted.
# - Content-Disposition is `form-data` (any ASCII case), then `;`-separated
#   parameters read strictly left to right. A parameter's key is everything up
#   to the next `=` (trimmed, ASCII case-folded): `a; b=c` is one parameter
#   whose key is `a; b`. Its value is a quoted string (a backslash takes the
#   next character literally) or a token up to the next `;` (trimmed, not
#   empty). Only white space may follow a quoted string before the next `;`.
#   An unterminated quote, an empty token, a missing `=` or a trailing `;` is
#   malformed.
# - `name`, `filename` and `filename*` may each appear once; other keys are
#   ignored. `name` must be present and not empty. `filename*` wins over
#   `filename` and is `UTF-8'lang'percent-encoded`, strictly: only the UTF-8
#   charset, `%` followed by two hex digits, a UTF-8 result and no control
#   characters.
# - A part is a file exactly when it has a filename (even an empty one); its
#   content type is the Content-Type value as sent, or None.
#
# Every scan below moves forward through the value and never revisits text,
# so time is linear in the header length, which the multipart split bounds at
# 8 KiB per part (`_MAX_PART_HEADER_BYTES`).

_INVALID_PART_HEADERS = "Invalid multipart part headers"
# Rust's `char::is_whitespace` (Unicode White_Space), which `str::trim` uses.
# Python's `str.strip()` would also strip U+001C to U+001F; Rust does not.
_WHITESPACE = "".join(
    map(
        chr,
        (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0x85, 0xA0, 0x1680)
        + tuple(range(0x2000, 0x200B))
        + (0x2028, 0x2029, 0x202F, 0x205F, 0x3000),
    )
)
_WHITESPACE_RUN = re.compile(f"[{_WHITESPACE}]*")
# Printable ASCII except ":", as natively.
_HEADER_NAME = re.compile(r"[!-9;-~]+")
# The plain run of a quoted string, up to its next quote or backslash.
_QUOTED_RUN = re.compile(r'[^"\\]*')
_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")
# Unicode category Cc, as Rust's `char::is_control`.
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _is_ascii_word(text: str, word: str) -> bool:
    """``text`` equals lowercase ``word`` ignoring ASCII case only."""
    return text.isascii() and text.lower() == word


def _header_parameters(value: str) -> tuple[str, str | None]:
    """The field name and optional filename of a ``Content-Disposition``.

    One left-to-right pass with the native grammar (see above); anything it
    does not accept is a 400 with the native detail.
    """
    length = len(value)
    position = _WHITESPACE_RUN.match(value).end()
    kind_end = value.find(";", position)
    if kind_end == -1:
        kind_end = length
    if not _is_ascii_word(value[position:kind_end].strip(_WHITESPACE), "form-data"):
        raise HTTPException(400, _INVALID_PART_HEADERS)
    position = kind_end
    parameters: dict[str, str] = {}
    while position < length:
        # Each parameter starts at a ";"; anything else after a value is junk.
        if value[position] != ";":
            raise HTTPException(400, _INVALID_PART_HEADERS)
        position = _WHITESPACE_RUN.match(value, position + 1).end()
        equals = value.find("=", position)
        if equals == -1:
            # Also a trailing ";", which the native parser refuses.
            raise HTTPException(400, _INVALID_PART_HEADERS)
        key = value[position:equals].strip(_WHITESPACE)
        position = _WHITESPACE_RUN.match(value, equals + 1).end()
        if position < length and value[position] == '"':
            pieces = []
            position += 1
            while True:
                run_end = _QUOTED_RUN.match(value, position).end()
                pieces.append(value[position:run_end])
                if run_end == length:
                    raise HTTPException(400, _INVALID_PART_HEADERS)  # Unterminated.
                if value[run_end] == '"':
                    position = run_end + 1
                    break
                # A backslash: the next character, whatever it is, literally.
                if run_end + 1 == length:
                    raise HTTPException(400, _INVALID_PART_HEADERS)
                pieces.append(value[run_end + 1])
                position = run_end + 2
            parameter = "".join(pieces)
            position = _WHITESPACE_RUN.match(value, position).end()
        else:
            token_end = value.find(";", position)
            if token_end == -1:
                token_end = length
            parameter = value[position:token_end].strip(_WHITESPACE)
            if not parameter:
                raise HTTPException(400, _INVALID_PART_HEADERS)
            position = token_end
        if key.isascii():
            key = key.lower()
        if key in ("name", "filename", "filename*"):
            if key in parameters:
                raise HTTPException(400, _INVALID_PART_HEADERS)
            parameters[key] = parameter
    name = parameters.get("name")
    if not name:
        raise HTTPException(400, _INVALID_PART_HEADERS)
    extended = parameters.get("filename*")
    if extended is not None:
        return name, _extended_filename(extended)
    return name, parameters.get("filename")


def _extended_filename(value: str) -> str:
    """``UTF-8'lang'percent-encoded`` (RFC 5987), exactly as natively.

    Only the UTF-8 charset; every ``%`` is followed by two hex digits; the
    result is UTF-8 and holds no control character (NUL, CR, LF, ...), which a
    quoted ``filename`` cannot carry either. Anything else is a 400.
    """
    pieces = value.split("'", 2)
    if len(pieces) != 3 or not _is_ascii_word(pieces[0], "utf-8"):
        raise HTTPException(400, _INVALID_PART_HEADERS)
    encoded = pieces[2].encode("utf-8").split(b"%")
    decoded = bytearray(encoded[0])
    for piece in encoded[1:]:
        if len(piece) < 2 or piece[0] not in _HEX_DIGITS or piece[1] not in _HEX_DIGITS:
            raise HTTPException(400, _INVALID_PART_HEADERS)
        decoded.append(int(piece[:2], 16))
        decoded += piece[2:]
    try:
        filename = decoded.decode("utf-8")
    except UnicodeDecodeError as error:
        raise HTTPException(400, _INVALID_PART_HEADERS) from error
    if _CONTROL_CHARACTER.search(filename):
        raise HTTPException(400, _INVALID_PART_HEADERS)
    return filename


def _part_headers(block: bytes) -> tuple[dict[str, str], str, str | None, str | None]:
    """A part's headers, field name, filename and content type, as natively."""
    try:
        text = block.decode("utf-8")
    except UnicodeDecodeError as error:
        raise HTTPException(400, _INVALID_PART_HEADERS) from error
    lines: list[tuple[str, str]] = []
    if text:
        for line in text.split("\r\n"):
            if len(lines) == _MAX_PART_HEADERS:
                raise HTTPException(400, "Too many multipart part headers")
            name, colon, value = line.partition(":")
            if (
                not colon
                or not _HEADER_NAME.fullmatch(name)
                or "\r" in value
                or "\n" in value
                or "\0" in value
            ):
                raise HTTPException(400, _INVALID_PART_HEADERS)
            lines.append((name.lower(), value.strip(_WHITESPACE)))
    disposition = None
    content_type = None
    for name, value in lines:
        if name == "content-disposition":
            if disposition is not None:
                raise HTTPException(400, _INVALID_PART_HEADERS)
            disposition = value
        elif name == "content-type":
            if content_type is not None:
                raise HTTPException(400, _INVALID_PART_HEADERS)
            content_type = value
    if disposition is None:
        raise HTTPException(400, "A multipart part has no Content-Disposition")
    field, filename = _header_parameters(disposition)
    # The native parser hands Python its header pairs; a repeated header
    # keeps its last value in the mapping, as there.
    return dict(lines), field, filename, content_type


def _multipart_form(
    content_type: str,
    body: bytes,
    max_files: float = 1000,
    max_fields: float = 1000,
    max_part_size: int | None = None,
) -> FormData:
    """Parse a buffered ``multipart/form-data`` body into ``FormData``.

    Part headers follow the native parser's grammar exactly, so this and
    ``Form()``/``File()`` parameters agree on every part. Text parts are
    always decoded as UTF-8 whatever charset a part declares: a client-named
    codec is never looked up.
    """
    fields: list[tuple[str, Any]] = []
    files = 0
    for block, payload in _multipart_parts(content_type, body):
        headers, name, filename, part_type = _part_headers(block)
        if filename is None:
            if len(fields) - files >= max_fields:
                raise HTTPException(400, "Too many form fields")
            if max_part_size is not None and len(payload) > max_part_size:
                raise HTTPException(400, "Form field too large")
            fields.append((name, payload.decode("utf-8", errors="replace")))
        else:
            files += 1
            if files > max_files:
                raise HTTPException(400, "Too many form files")
            fields.append((name, UploadFile(filename, part_type, headers, payload)))
    return FormData(fields)


current_request: contextvars.ContextVar[Request | None] = contextvars.ContextVar(
    "bessemer_request", default=None
)
