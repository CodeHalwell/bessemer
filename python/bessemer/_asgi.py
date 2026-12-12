"""ASGI interoperability: standard ASGI middleware and mounted ASGI apps.

Bessemer's transport is native, so there is no ASGI server underneath it.
These helpers translate one admitted request into an ASGI ``http`` scope and
its single ``http.request`` message, and translate the ASGI messages an app
sends back into a Bessemer ``Response``. Nothing here runs unless an app adds
ASGI middleware or mounts an ASGI app; every other route keeps its native path.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import Any
from urllib.parse import unquote

from .background import BackgroundTask
from .middleware import _root_path
from .responses import _FORBIDDEN_HEADERS, Response, StreamingResponse

try:
    from ._native import _encode_plain_json
except ImportError:  # pragma: no cover - exercised only without the extension.
    _encode_plain_json = None

_LOG = logging.getLogger("bessemer.asgi")

_ASGI = {"version": "3.0", "spec_version": "2.4"}
_DONE = object()
# The scope key the innermost app reads to find the route a request belongs to.
CALL_KEY = "bessemer.call"
_JSON_TYPE = (b"content-type", b"application/json")


def build_scope(request, *, root_path: str | None = None) -> dict[str, Any]:
    """The ASGI ``http`` scope of an admitted request.

    ``state`` is the request's own ``request.state`` namespace dictionary, so
    a middleware that writes ``scope["state"]`` is seen through
    ``request.state``, as in Starlette.
    """
    path = request.path
    query = request.query_string
    client = request._client
    if root_path is None:
        root_path = getattr(request.app, "_mount_prefix", lambda: "")()
    test_root = request.__dict__.get("_testclient_root", "")
    return {
        "type": "http",
        "app": request.app,
        "path_params": dict(request.path_params),
        "asgi": _ASGI,
        "http_version": request.http_version,
        "method": request.method,
        "scheme": request.scheme,
        # The native request path keeps its percent-escapes; ASGI's ``path``
        # is decoded and ``raw_path`` keeps the bytes as sent.
        "path": unquote(path if test_root else _root_path(request) + path),
        "raw_path": path.encode("latin-1", errors="replace"),
        "query_string": query.encode("latin-1") if query else b"",
        "root_path": test_root + root_path,
        "headers": request.headers.raw,
        "client": None
        if client is None
        else (str(client), getattr(client, "port", None) or 0),
        "server": None,
        "state": request.state.__dict__,
        "extensions": {},
    }


def _response_headers(raw) -> list[tuple[str, str]]:
    headers = []
    for name, value in raw:
        name = bytes(name).decode("latin-1")
        if name.lower() in _FORBIDDEN_HEADERS:
            # The runtime frames the body itself.
            continue
        headers.append((name, bytes(value).decode("latin-1")))
    return headers


def _declared_length(raw):
    lengths = [value for name, value in raw if name.lower() == b"content-length"]
    if len(lengths) == 1 and len(lengths[0]) <= 20 and lengths[0].isdigit():
        length = int(lengths[0])
        if length < 1 << 64:
            return length
    return None


class _HeadResponse(Response):
    def __init__(self, status, headers, raw):
        super().__init__(status_code=status, headers=headers)
        self.length = _declared_length(raw)

    def to_native(self, *, max_bytes=None):
        return self.status_code, self.length, self.headers.raw, "head"


class _Exchange:
    """One call of an ASGI app: its receive and send channels.

    ``send`` waits until the previous message has been taken, so a streaming
    app is paced by the client. Once the response is complete or abandoned,
    ``receive`` reports ``http.disconnect``.
    """

    def __init__(
        self,
        app,
        scope: dict[str, Any],
        body: bytes,
        *,
        mounted=False,
        demand_body=False,
    ) -> None:
        self._body = body
        self.head = scope.get("method") == "HEAD"
        self._demand_body = demand_body or mounted
        self.delivered = asyncio.Event() if mounted else None
        self._received = False
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        self._next_demand: asyncio.Event | None = None
        self._finished = asyncio.Event()
        self.error: BaseException | None = None
        self.task = asyncio.get_running_loop().create_task(self._run(app, scope))
        self.task.add_done_callback(self._producer_done)

    def _producer_done(self, task) -> None:
        # Cancellation can occur even before _run starts. Wake a waiting
        # reader without blocking shutdown behind an unread response. If a
        # message is queued, _next will see task.done() after draining it.
        if self._queue.empty():
            self._queue.put_nowait((_DONE, None))

    async def _run(self, app, scope) -> None:
        try:
            await app(scope, self.receive, self.send)
        except asyncio.CancelledError:
            raise
        except BaseException as error:  # noqa: BLE001 -- Reported to the reader.
            self.error = error

    async def receive(self) -> dict[str, Any]:
        if not self._received:
            self._received = True
            return {"type": "http.request", "body": self._body, "more_body": False}
        await self._finished.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        if self._finished.is_set():
            raise OSError("the response has already finished")
        body = message["type"] == "http.response.body"
        more = body and message.get("more_body", False)
        start = message["type"] == "http.response.start"
        demand = asyncio.Event() if more or (start and self._demand_body) else None
        await self._queue.put((message, demand))
        del message
        if demand is not None:
            # Allow the ASGI producer to advance only on the next pull. A
            # full queue alone still lets it generate another large chunk.
            await demand.wait()
        elif body and self.delivered is not None:
            await self.delivered.wait()

    async def _next(self):
        if self._next_demand is not None:
            self._next_demand.set()
        if self.task.done() and self._queue.empty():
            message, self._next_demand = _DONE, None
        else:
            message, self._next_demand = await self._queue.get()
        if message is _DONE and self.task.cancelled():
            # The ASGI producer stopped independently. Cancellation of the
            # reader itself still propagates from the await above.
            raise RuntimeError("ASGI app cancelled before completing its response")
        if message is _DONE and self.error is not None:
            # Raised once, and held nowhere afterwards: the traceback names
            # this exchange's frames, so keeping the error (here or in a
            # local) would leave a cycle through the request.
            error, self.error = self.error, None
            try:
                raise error
            finally:
                del error
        return message

    async def _close(self) -> None:
        self._finished.set()
        task = self.task
        if not task.done():
            task.cancel()
            with suppress(BaseException):
                await task

    async def _complete(self) -> None:
        self._finished.set()
        while (message := await self._next()) is not _DONE:
            if message.get("type") == "http.response.body" and message.get("body"):
                raise RuntimeError("an ASGI app sent body after the response ended")

    async def finish_delivery(self):
        self._finished.set()
        self.delivered.set()
        await self.task
        if self.error is not None:
            error, self.error = self.error, None
            raise error

    async def response(self) -> Response:
        try:
            return await self._response()
        except BaseException:
            await self._close()
            raise

    async def _response(self) -> Response:
        start = await self._next()
        if start is _DONE:
            raise RuntimeError("an ASGI app returned without sending a response")
        if start.get("type") != "http.response.start":
            raise RuntimeError("an ASGI app must send http.response.start first")
        status = start["status"]
        raw = start.get("headers", ())
        headers = _response_headers(raw)
        if self._demand_body and not self.head and status not in (204, 205, 304):
            return StreamingResponse(
                _Body(self, length=_declared_length(raw)),
                status_code=status,
                headers=headers,
            )
        chunks: list[bytes] = []
        while True:
            message = await self._next()
            if message is _DONE:
                break
            if message.get("type") != "http.response.body":
                raise RuntimeError("an ASGI app sent an unexpected response message")
            chunk = bytes(message.get("body", b""))
            if not message.get("more_body", False):
                chunks.append(chunk)
                if self.delivered is None:
                    await self._complete()
                break
            if chunk:
                if self.head:
                    await self._close()
                    return _HeadResponse(status, headers, raw)
                chunks.append(chunk)
                return StreamingResponse(
                    _Body(self, chunks), status_code=status, headers=headers
                )
        if self.head:
            return _HeadResponse(status, headers, raw)
        return Response(b"".join(chunks), status_code=status, headers=headers)


class _Body:
    """The rest of a streamed ASGI response, as an async iterator.

    Closing it, even before the first chunk was read, stops the app.
    """

    def __init__(
        self, exchange: _Exchange, first: list[bytes] | None = None, *, length=None
    ) -> None:
        self._exchange = exchange
        self._first = first
        self.length = self._remaining = length
        self._last = False
        self._ended = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        if self._first:
            return self._first.pop(0)
        if self._ended:
            raise StopAsyncIteration
        exchange = self._exchange
        try:
            while not self._last:
                message = await exchange._next()
                if message is _DONE:
                    if self._remaining:
                        raise RuntimeError(
                            "ASGI response is shorter than its Content-Length"
                        )
                    break
                if message.get("type") != "http.response.body":
                    raise RuntimeError(
                        "an ASGI app sent an unexpected response message"
                    )
                chunk = bytes(message.get("body", b""))
                self._last = not message.get("more_body", False)
                if self._remaining is not None:
                    self._remaining -= len(chunk)
                    if self._remaining < 0 or (self._last and self._remaining):
                        del chunk, message
                        raise RuntimeError(
                            "ASGI response body disagrees with its Content-Length"
                        )
                if chunk:
                    return chunk
            if self._last and exchange.delivered is None:
                await exchange._complete()
        except BaseException:
            await exchange._close()
            raise
        self._ended = True
        if exchange.delivered is None:
            await exchange._close()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self._ended = True
        await self._exchange._close()


async def call_asgi(
    app, scope: dict[str, Any], body: bytes, *, demand_body=False
) -> Response:
    """Run an ASGI app for one request and return its response.

    The native transport takes the headers at response.start and requests
    each body message on demand. The Python-only caller also supports
    buffered responses. Errors before response.start become route errors.
    """
    return await _Exchange(app, scope, body, demand_body=demand_body).response()


def _encode_json(value: Any, limit: int | None) -> bytes:
    if _encode_plain_json is not None:
        encoded = _encode_plain_json(value, limit)
        if encoded is not None:
            return encoded
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


async def _send_stream(body, status, headers, scope, send, close_stream):
    # The stream owns the route's dependency exit stack: if the client
    # leaves or middleware fails at any send, close it to completion
    # before the failure propagates.
    try:
        if body._asgi_length is not None:
            headers.append((b"content-length", str(body._asgi_length).encode("ascii")))
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        if scope is not None and scope["method"] == "HEAD":
            await close_stream(body)
        else:
            while (chunk := await body.next_asgi()) is not None:
                sent = send(
                    {"type": "http.response.body", "body": chunk, "more_body": True}
                )
                del chunk
                await sent
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    except BaseException:
        await close_stream(body)
        raise


async def send_envelope(
    envelope,
    send,
    limit: int | None,
    close_stream,
    *,
    worker=None,
    future=None,
    scope=None,
) -> None:
    """Send a route's native response envelope as ASGI messages.

    This is the innermost app under ASGI middleware, so the middleware sees a
    normal ASGI response: JSON is encoded here and a stream is pulled chunk
    by chunk.
    """
    if len(envelope) == 2:
        status, body = envelope
        raw, kind = (), "json"
    else:
        status, body, raw, kind = envelope
    headers = [
        (name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in raw
    ]
    if kind in ("json", "json_bytes") and not any(
        name == b"content-type" for name, _ in headers
    ):
        headers.append(_JSON_TYPE)
    if kind == "stream":
        return await _send_stream(body, status, headers, scope, send, close_stream)
    if kind == "file":
        try:
            # Select the representation before middleware sees response.start.
            # Both selection (including range seek) and reads use the worker's
            # cancellation-safe pool path: cancellation waits for actual I/O
            # completion before the finally block can close the handle.
            status, headers = await worker._call_sync(
                body.prepare,
                (status, headers, scope["headers"], scope["method"]),
                {},
                future,
            )
            await send(
                {"type": "http.response.start", "status": status, "headers": headers}
            )
            while chunk := await worker._call_sync(body.read_chunk, (), {}, future):
                sent = send(
                    {
                        "type": "http.response.body",
                        "body": bytes(chunk),
                        "more_body": True,
                    }
                )
                del chunk
                await sent
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            body.close()
        return
    if kind == "head":
        if body is not None:
            headers.append((b"content-length", str(body).encode("ascii")))
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": b""})
        return
    if kind == "json":
        body = _encode_json(body, limit)
    else:
        body = bytes(body)
    if status in (204, 205, 304):
        body = b""
    if status not in (204, 304):
        headers.append((b"content-length", str(len(body)).encode("latin-1")))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class InnerApp:
    """The ASGI app at the centre of an ASGI middleware stack.

    It runs the route the native router already matched (with its HTTP
    middleware) for the request carried in the scope, after exposing the
    scope as middleware left it through ``request.scope``. An error that no
    exception handler answered is raised from here, after the route's
    dependencies have been torn down, so the middleware around it sees the
    exception as it would from a Starlette application.
    """

    def __init__(self, worker) -> None:
        self._worker = worker

    async def __call__(self, scope, receive, send) -> None:
        call = scope.get(CALL_KEY) if scope.get("type") == "http" else None
        if call is None:
            raise RuntimeError("Bessemer's ASGI middleware stack serves HTTP routes")
        route_id, arguments, future, request = call
        request._scope = scope
        request._receive = receive
        worker = self._worker
        # The route runs in this task, whose context is a copy of the
        # invocation's. Its dependency cleanup and any stream it starts must
        # run in the same context, or a ContextVar token reset fails.
        outer = future._context
        future._context = asyncio.current_task().get_context()
        try:
            envelope = await worker._invoke_routed(route_id, arguments, future, request)
        finally:
            request._receive = None
            future._context = outer
        await send_envelope(
            envelope,
            send,
            worker.max_response_size,
            worker._close_stream_shielded,
            worker=worker,
            future=future,
            scope=scope,
        )


def build_stack(app, inner):
    """Wrap ``inner`` in ``app``'s ASGI middleware, the last added outermost."""
    wrapped = inner
    for cls, args, kwargs in app._asgi_middleware:
        wrapped = cls(wrapped, *args, **kwargs)
    return wrapped


def mount_endpoint(asgi_app, prefix: str):
    """A route handler serving a mounted ASGI app below ``prefix``.

    As in Starlette, ``path`` stays the full path and ``root_path`` gains the
    mount prefix (with any prefix of the mounts above it).
    """
    from .params import Depends
    from .request import Request

    async def mounted_exchange(request):
        owner = request.app
        outer = getattr(request, "_scope", None)
        if outer is None:
            root = (owner._mount_prefix() if owner is not None else "") + prefix
            scope = build_scope(request, root_path=root)
        else:
            # Under ASGI middleware: keep what it added (session, user, ...).
            scope = dict(outer)
            scope["root_path"] = outer.get("root_path", "") + prefix
            scope.pop(CALL_KEY, None)
        exchange = _Exchange(asgi_app, scope, await request.body(), mounted=True)
        try:
            yield exchange
        finally:
            await exchange._close()

    mounted_exchange.__annotations__ = {"request": Request}
    dependency = Depends(mounted_exchange)

    async def endpoint(exchange=dependency):
        response = await exchange.response()
        if not exchange.task.done():
            response.background = BackgroundTask(exchange.finish_delivery)
        return response

    endpoint.__name__ = f"mount_{prefix.strip('/').replace('/', '_') or 'root'}"
    return endpoint
