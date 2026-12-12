"""WebSocket sessions. Framing, ping/pong and the close handshake run in Rust."""

from __future__ import annotations

import asyncio
import collections
import enum
import functools
import json
import math
from collections.abc import AsyncIterator, Iterable, Mapping
from typing import Any

from .dependencies import DependencyResolver
from .request import HTTPConnection, Request, RequestValidationError
from .responses import jsonable

try:
    from ._native import _parse_json as _native_parse_json
except ImportError:
    _native_parse_json = None

_TEXT, _BINARY, _CLOSE = 1, 2, 8


def _boolean(value: str) -> bool:
    value = value.lower()
    if value in ("1", "true", "t", "yes", "y", "on"):
        return True
    if value in ("0", "false", "f", "no", "n", "off"):
        return False
    raise ValueError("Expected a boolean")


def _number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Expected a finite number")
    return number


def _handshake_parser(parameter):
    kind = parameter["type"]
    if kind == "str":
        return str
    try:
        from pydantic_core import SchemaValidator
    except ImportError:
        return {"bool": _boolean, "float": _number, "int": int}[kind]
    schema = {"type": kind, **parameter.get("constraints", {})}
    if kind == "float":
        schema["allow_inf_nan"] = False
    return SchemaValidator(schema).validate_python


def _handshake_bindings(route, plan):
    bindings = plan.bindings
    if plan is route.plan:
        bindings = (*route.before, *bindings)
    # Query models and sequences are compiled as internal extractors with
    # no dependency cache key. Validate these after the declared dependencies.
    children = []
    extractors = []
    for binding in bindings:
        if binding.kind == "input":
            continue
        if (
            binding.kind == "dependency"
            and route.dependencies[binding.dependency].key is None
        ):
            extractors.append(binding)
        else:
            children.append(binding)
    return (*children, *extractors)


def _handshake_inputs(route):
    """Keep each callable's inputs with that node of the dependency graph."""
    fields = {item["name"]: item for item in route.declaration["parameters"]}
    order = ("path", "query", "header", "cookie")
    inputs = {}
    for plan in (*route.dependencies, route.plan):
        parameters = []
        for binding in plan.bindings:
            if binding.kind == "input":
                field = fields[binding.key]
                parse = _handshake_parser(field)
                validate = route.input_validators.get(binding.key)
                parameters.append((binding.name, field, parse, validate))
        parameters.sort(key=lambda item: order.index(item[1]["source"]))
        inputs[plan.id] = _handshake_bindings(route, plan), parameters
    return inputs


class _WebSocketResolver(DependencyResolver):
    """Solve children before validating the inputs of their parent callable."""

    async def handshake(self, websocket, inputs):
        self.websocket = websocket
        self.inputs = inputs
        return await self.arguments_for(self.route.plan)

    async def arguments_for(self, plan):
        arguments = {}
        errors = []
        bindings, parameters = self.inputs[plan.id]
        for binding in bindings:
            try:
                value = await self.binding(binding)
            except RequestValidationError as error:
                # A missing input skips this child. Still visit siblings so
                # their checks can run and their validation errors accumulate.
                errors.extend(error.errors())
            else:
                if binding.name:
                    arguments[binding.name] = value
        arguments.update(self.websocket._arguments(parameters, errors))
        if errors:
            raise RequestValidationError(errors)
        return arguments


class WebSocketState(enum.IntEnum):
    """Connection state matching Starlette's ``WebSocketState``."""

    CONNECTING = 0
    CONNECTED = 1
    DISCONNECTED = 2
    RESPONSE = 3


class WebSocketDisconnect(Exception):
    """The peer closed the connection, or it was lost (code 1006)."""

    def __init__(self, code: int = 1000, reason: str = "") -> None:
        super().__init__(code, reason)
        self.code = code
        self.reason = reason


class WebSocketException(Exception):
    """Raise in a WebSocket handler or dependency to close with ``code``.

    Before ``accept`` this refuses the handshake, as in FastAPI.
    """

    def __init__(self, code: int, reason: str | None = None) -> None:
        if type(code) is not int or not (
            # The codes the native transport sends (src/websocket.rs).
            1000 <= code <= 1003 or 1007 <= code <= 1014 or 3000 <= code <= 4999
        ):
            raise ValueError("WebSocketException needs a valid close code")
        reason = reason or ""
        if len(reason.encode("utf-8")) > 123:
            raise ValueError("WebSocket close reasons are at most 123 bytes")
        super().__init__(code, reason)
        self.code = code
        self.reason = reason


def _resolve(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


def _on_loop(loop, callback, *args) -> None:
    # The Rust loop also serves the transport on its own thread. Native
    # delivery there can update loop-owned state directly; other I/O threads
    # still schedule the callback through the thread-safe queue.
    if asyncio._get_running_loop() is loop:
        callback(*args)
    else:
        loop.call_soon_threadsafe(callback, *args)


class WebSocket(HTTPConnection):
    """One accepted (or pending) WebSocket connection.

    Messages arrive whole and already validated: text is UTF-8 checked in Rust
    and fragmented messages are reassembled natively. ``send_*`` waits only
    when more than 1 MiB is queued for a slow client.
    """

    def __init__(
        self,
        channel=None,
        request=None,
        loop=None,
        *,
        scope=None,
        receive=None,
        send=None,
    ):
        if isinstance(channel, dict):
            scope = channel
            if receive is None:
                receive = request
            if send is None:
                send = loop
        self._asgi = None
        if scope is not None:
            from starlette.websockets import WebSocket as ASGISocket

            if not callable(receive) or not callable(send):
                raise TypeError("ASGI WebSocket requires receive and send")
            self._asgi = ASGISocket(scope, receive, send)
            self._scope = scope
            request = Request(scope=scope)
        elif request is None and (channel is None or loop is None):
            raise TypeError("WebSocket requires an ASGI scope or a native channel")
        self._channel = channel
        self.request = request
        self._loop = loop
        self._queue: collections.deque[tuple[int, Any]] = collections.deque()
        # Futures of receivers waiting for messages; an arrival wakes every
        # one of them, so none is stranded when another one starts waiting.
        self._waiters: list[asyncio.Future] | None = None
        self._accepted = False
        self._close_code: int | None = None
        self._close_reason = ""
        self.client_state = WebSocketState.CONNECTING
        self.application_state = WebSocketState.CONNECTING

    async def _asgi_call(self, method, *args, **kwargs):
        from starlette.websockets import WebSocketDisconnect as Disconnected

        try:
            return await getattr(self._asgi, method)(*args, **kwargs)
        except Disconnected as exc:
            raise WebSocketDisconnect(exc.code, exc.reason) from exc
        finally:
            self.application_state = WebSocketState[self._asgi.application_state.name]
            self.client_state = WebSocketState[self._asgi.client_state.name]
            self._accepted = self.application_state == WebSocketState.CONNECTED

    async def send_denial_response(self, response):
        """Refuse an unaccepted connection with an HTTP response."""
        if self._asgi is not None:
            return await self._asgi_call("send_denial_response", response)
        if self.application_state != WebSocketState.CONNECTING:
            raise RuntimeError("WebSocket already accepted or closed")
        from .responses import Response

        # Buffered Bessemer responses work without the optional ASGI packages.
        if (
            isinstance(response, Response)
            and type(response).__call__ is Response.__call__
        ):
            body = response.body
            self._start_denial(response.status_code, response.raw_headers)
            self._denial_body(body, False)
            if response.background is not None:
                await response.background()
            return
        await response(self.scope, self.receive_asgi, self.send)

    def _start_denial(self, status, headers):
        if self.application_state != WebSocketState.CONNECTING:
            raise RuntimeError("WebSocket already accepted or closed")
        self._channel.deny_start(status, list(headers))
        self.application_state = WebSocketState.RESPONSE

    def _denial_body(self, body, more):
        if self.application_state != WebSocketState.RESPONSE:
            raise RuntimeError("WebSocket denial response has not started")
        if not isinstance(body, (bytes, bytearray, memoryview)):
            raise TypeError("WebSocket denial body requires bytes")
        try:
            self._channel.deny_body(bytes(body), more)
        except RuntimeError:
            self.application_state = WebSocketState.DISCONNECTED
            raise
        if not more:
            self.application_state = WebSocketState.DISCONNECTED

    def _input(self, source: str, alias: str):
        if source == "path":
            return self.path_params.get(alias)
        if source == "query":
            return self.query_params.get(alias)
        if source == "header":
            values = self.headers.getlist(alias)
            if len(values) > 1:
                raise ValueError("Repeated scalar header")
            return values[0] if values else None
        return self.cookies.get(alias)

    def _arguments(self, fields, errors):
        from .worker import Worker

        values = {}
        for name, field, parse, validate in fields:
            location = [field["source"], field["alias"]]
            try:
                raw = self._input(*location)
                if raw is None and field["required"]:
                    errors.append(
                        {"type": "missing", "loc": location, "msg": "Field required"}
                    )
                    continue
                value = field["default"] if raw is None else parse(raw)
                values[name] = validate(value) if validate else value
            except (TypeError, ValueError) as error:
                errors.extend(Worker._details(error, location, "Invalid request input"))
        return values

    @property
    def scope(self) -> dict[str, Any]:
        scope = getattr(self, "_scope", None)
        if scope is None:
            scope = dict(self.request.scope)
            scope["type"] = "websocket"
            scope["extensions"] = {
                **scope.get("extensions", {}),
                "websocket.http.response": {},
            }
            scope["scheme"] = "wss" if self.request.scheme in ("https", "wss") else "ws"
            scope["subprotocols"] = [
                item.strip()
                for header in self.headers.getlist("sec-websocket-protocol")
                for item in header.split(",")
                if item.strip()
            ]
            self._scope = scope
        return scope

    @property
    def headers(self):
        return self.request.headers

    @property
    def path(self) -> str:
        return self.request.path

    @property
    def path_params(self) -> Mapping[str, str]:
        return self.request.path_params

    @property
    def query_params(self) -> Mapping[str, str]:
        return self.request.query_params

    @property
    def cookies(self) -> Mapping[str, str]:
        return self.request.cookies

    @property
    def client(self):
        return self.request.client

    @property
    def url(self):
        return self.request.url

    @property
    def base_url(self):
        return self.request.base_url

    @property
    def app(self):
        return self.request.app

    @property
    def state(self):
        """Per-connection state, as ``request.state`` is per request."""
        return self.request.state

    @property
    def client_certificate(self) -> bytes | None:
        """The verified TLS client certificate (leaf, DER), under mutual TLS."""
        return self.request.client_certificate

    def url_for(self, name: str, /, **path_params: Any) -> str:
        """Return the absolute URL of the route called ``name``."""
        return self.request.url_for(name, **path_params)

    @property
    def accepted(self) -> bool:
        return self._accepted

    async def accept(
        self,
        subprotocol: str | None = None,
        headers: Iterable[tuple[bytes | str, bytes | str]]
        | Mapping[str, str]
        | None = None,
    ) -> None:
        if self._accepted:
            raise RuntimeError("WebSocket is already accepted")
        if self.application_state != WebSocketState.CONNECTING:
            raise RuntimeError("WebSocket handshake is no longer pending")
        raw_headers: list[tuple[bytes, bytes]] | None = None
        if headers is not None:
            pairs = headers.items() if isinstance(headers, Mapping) else headers
            raw_headers = [
                (
                    k.encode("latin-1") if isinstance(k, str) else bytes(k),
                    v.encode("latin-1") if isinstance(v, str) else bytes(v),
                )
                for k, v in pairs
            ]
        if self._asgi is not None:
            return await self._asgi_call(
                "accept", subprotocol=subprotocol, headers=raw_headers
            )
        deliver = functools.partial(_on_loop, self._loop, self._push)
        if raw_headers:
            self._channel.accept(deliver, subprotocol, raw_headers)
        else:
            self._channel.accept(deliver, subprotocol)
        self._accepted = True
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED

    def _push(self, batch) -> None:
        self._queue.extend(batch)
        waiters = self._waiters
        if waiters:
            self._waiters = None
            for waiter in waiters:
                if not waiter.done():
                    waiter.set_result(None)

    def _take(self) -> tuple[int, Any] | None:
        """The next queued message, or None when the receiver must wait."""
        if not self._accepted:
            raise RuntimeError("accept the WebSocket before receiving")
        if not self._queue:
            if self._close_code is not None:
                self.client_state = WebSocketState.DISCONNECTED
                raise WebSocketDisconnect(self._close_code, self._close_reason)
            return None
        kind, payload = message = self._queue.popleft()
        if kind == _CLOSE:
            if isinstance(payload, tuple):
                self._close_code, self._close_reason = payload
            else:
                self._close_code = payload
            self.client_state = WebSocketState.DISCONNECTED
            raise WebSocketDisconnect(self._close_code, self._close_reason)
        self._channel.ack(1)
        return message

    def _waiter(self) -> asyncio.Future:
        waiter = self._loop.create_future()
        if self._waiters is None:
            self._waiters = []
        self._waiters.append(waiter)
        return waiter

    def _forget(self, waiter: asyncio.Future) -> None:
        if self._waiters is not None and waiter in self._waiters:
            self._waiters.remove(waiter)

    # Each receive awaits the arrival future itself, so a waiting receive is
    # one coroutine frame for the loop to resume, not two.

    async def receive(self, *, asgi: bool = False) -> str | bytes | dict[str, Any]:
        """Return the next native payload, or an ASGI event with ``asgi=True``.

        A socket constructed directly from an ASGI scope always returns events.
        """
        if self._asgi is not None:
            return await self._asgi_call("receive")
        if asgi:
            return await self.receive_asgi()
        while (message := self._take()) is None:
            waiter = self._waiter()
            try:
                await waiter
            finally:
                self._forget(waiter)
        return message[1]

    async def receive_asgi(self) -> dict[str, Any]:
        """Receive an ASGI connect, data or disconnect event on either transport."""
        if self._asgi is not None:
            return await self._asgi_call("receive")
        if self.client_state == WebSocketState.CONNECTING:
            self.client_state = WebSocketState.CONNECTED
            return {"type": "websocket.connect"}
        if self.client_state == WebSocketState.DISCONNECTED:
            raise RuntimeError("Cannot receive after a disconnect message")
        try:
            data = await self.receive()
        except WebSocketDisconnect as error:
            return {
                "type": "websocket.disconnect",
                "code": error.code,
                "reason": error.reason,
            }
        key = "text" if isinstance(data, str) else "bytes"
        return {"type": "websocket.receive", key: data}

    async def receive_text(self) -> str:
        if self._asgi is not None:
            return await self._asgi_call("receive_text")
        while (message := self._take()) is None:
            waiter = self._waiter()
            try:
                await waiter
            finally:
                self._forget(waiter)
        kind, payload = message
        if kind != _TEXT:
            raise TypeError("expected a text WebSocket message")
        return payload

    async def receive_bytes(self) -> bytes:
        if self._asgi is not None:
            return await self._asgi_call("receive_bytes")
        while (message := self._take()) is None:
            waiter = self._waiter()
            try:
                await waiter
            finally:
                self._forget(waiter)
        kind, payload = message
        if kind != _BINARY:
            raise TypeError("expected a binary WebSocket message")
        return payload

    async def receive_json(self, mode: str = "text") -> Any:
        if mode not in {"text", "binary"}:
            raise ValueError("mode must be 'text' or 'binary'")
        data = (
            (await self.receive_text()).encode("utf-8")
            if mode == "text"
            else await self.receive_bytes()
        )
        if _native_parse_json is not None:
            return _native_parse_json(data)
        return json.loads(data)

    def _check_send(self) -> None:
        if self.application_state != WebSocketState.CONNECTED:
            raise RuntimeError("WebSocket must be connected before sending")

    async def _send(self, opcode: int, data: bytes) -> None:
        self._check_send()
        try:
            wait = self._channel.send(opcode, data)
        except RuntimeError:
            self.application_state = WebSocketState.DISCONNECTED
            raise WebSocketDisconnect(self._close_code or 1006) from None
        if wait:
            await self._drained()

    def _drained(self) -> asyncio.Future:
        future = self._loop.create_future()
        self._channel.on_drain(
            functools.partial(_on_loop, self._loop, _resolve, future)
        )
        return future

    async def send(self, message: Mapping[str, Any]) -> None:
        """Send an ASGI WebSocket event, including HTTP denial messages."""
        if self._asgi is not None:
            return await self._asgi_call("send", message)
        msg_type = message.get("type")
        if self.application_state == WebSocketState.DISCONNECTED:
            raise RuntimeError("Cannot send after a close message")
        if msg_type == "websocket.http.response.body":
            self._denial_body(message.get("body", b""), message.get("more_body", False))
            return
        if self.application_state == WebSocketState.RESPONSE:
            raise RuntimeError("Expected a websocket.http.response.body message")
        if msg_type == "websocket.http.response.start":
            self._start_denial(message["status"], message.get("headers", ()))
            return
        if msg_type == "websocket.accept":
            await self.accept(
                subprotocol=message.get("subprotocol"),
                headers=message.get("headers"),
            )
            return
        if msg_type == "websocket.close":
            await self.close(
                code=message.get("code", 1000),
                reason=message.get("reason") or "",
            )
            return
        if msg_type == "websocket.send":
            if self.application_state != WebSocketState.CONNECTED:
                raise RuntimeError("accept the WebSocket before sending")
            if message.get("text") is not None:
                await self.send_text(message["text"])
            elif message.get("bytes") is not None:
                await self.send_bytes(message["bytes"])
            else:
                raise ValueError("websocket.send message requires 'text' or 'bytes'")
            return
        raise ValueError(f"Unsupported WebSocket ASGI message type: {msg_type!r}")

    async def send_text(self, data: str) -> None:
        if self._asgi is not None:
            return await self._asgi_call("send_text", data)
        self._check_send()
        if not isinstance(data, str):
            raise TypeError("send_text requires str")
        # _send inlined: a send that need not wait completes in this frame.
        try:
            wait = self._channel.send(_TEXT, data.encode("utf-8"))
        except RuntimeError:
            self.application_state = WebSocketState.DISCONNECTED
            raise WebSocketDisconnect(self._close_code or 1006) from None
        if wait:
            await self._drained()

    async def send_bytes(self, data: bytes | bytearray | memoryview) -> None:
        if self._asgi is not None:
            return await self._asgi_call("send_bytes", bytes(data))
        self._check_send()
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("send_bytes requires bytes")
        try:
            wait = self._channel.send(_BINARY, bytes(data))
        except RuntimeError:
            self.application_state = WebSocketState.DISCONNECTED
            raise WebSocketDisconnect(self._close_code or 1006) from None
        if wait:
            await self._drained()

    async def send_json(self, data: Any, mode: str = "text") -> None:
        if mode not in {"text", "binary"}:
            raise ValueError("mode must be 'text' or 'binary'")
        encoded = json.dumps(
            jsonable(data), ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        if self._asgi is not None:
            if mode == "text":
                return await self.send_text(encoded.decode())
            return await self.send_bytes(encoded)
        await self._send(_TEXT if mode == "text" else _BINARY, encoded)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Close the session; before ``accept`` this denies the handshake (403)."""
        if self._asgi is not None:
            return await self._asgi_call("close", code, reason)
        if self.application_state == WebSocketState.RESPONSE:
            raise RuntimeError("Expected a websocket.http.response.body message")
        try:
            self._channel.close(code, reason)
        except RuntimeError as error:
            raise ValueError(str(error)) from None
        self.application_state = WebSocketState.DISCONNECTED

    async def iter_text(self) -> AsyncIterator[str]:
        try:
            while True:
                yield await self.receive_text()
        except WebSocketDisconnect:
            return

    async def iter_bytes(self) -> AsyncIterator[bytes]:
        try:
            while True:
                yield await self.receive_bytes()
        except WebSocketDisconnect:
            return

    async def iter_json(self) -> AsyncIterator[Any]:
        try:
            while True:
                yield await self.receive_json()
        except WebSocketDisconnect:
            return
