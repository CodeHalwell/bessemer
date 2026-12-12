"""An in-process HTTP test client that exercises the real native server.

``TestClient`` starts the application on a private loopback socket with the
same native request path, controls and worker as ``App.run``, and sends real
HTTP/1.1 requests to it. Use it as a context manager so lifespan startup and
shutdown run around the tests::

    from bessemer.testclient import TestClient

    with TestClient(app) as client:
        response = client.get("/items/1")
        assert response.status_code == 200
        assert response.json() == {"id": 1}
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import http.client
import http.cookiejar
import io
import json as _json
import os
import select
import socket
import struct
import threading
import types
import urllib.parse
import urllib.request
import uuid
import weakref
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager, suppress
from email.message import Message
from http.cookies import SimpleCookie
from typing import Any, Self

from .datastructures import URL, Address
from .websockets import WebSocketDisconnect

__all__ = [
    "TestClient",
    "TestResponse",
    "WebSocketDenied",
    "WebSocketTestSession",
]

_MISSING: Any = object()
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# Only these may be sent again after a kept-alive connection drops mid-request.
_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS", "TRACE", "PUT", "DELETE", "QUERY"})
_STALE = (
    http.client.RemoteDisconnected,
    ConnectionResetError,
    BrokenPipeError,
    ConnectionAbortedError,
)


def _file_part(value):
    filename, content, content_type = "upload", value, None
    if isinstance(value, tuple):
        filename, content, *rest = value
        content_type = rest[0] if rest else None
    elif isinstance(getattr(value, "name", None), str) and value.name:
        filename = os.path.basename(value.name) or "upload"
    if hasattr(content, "read"):
        content = content.read()
    if isinstance(content, str):
        content = content.encode()
    return filename, content, content_type


def _multipart(data: Mapping[str, Any], files) -> tuple[bytes, str]:
    """Encode fields and files as multipart/form-data, like httpx's ``files=``.

    Each file is ``content``, ``(filename, content)`` or
    ``(filename, content, content_type)``; content is bytes, str or a binary
    file object. Pass a list of ``(name, file)`` pairs to repeat a name.
    """
    boundary = uuid.uuid4().hex
    chunks: list[bytes] = []

    def part(disposition: str, content: bytes, content_type: str | None) -> None:
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; {disposition}\r\n".encode()
        )
        if content_type:
            chunks.append(f"Content-Type: {content_type}\r\n".encode())
        chunks.extend((b"\r\n", content, b"\r\n"))

    def quoted(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    for name, value in data.items():
        for item in value if isinstance(value, (list, tuple)) else [value]:
            part(f'name="{quoted(name)}"', str(item).encode(), None)
    pairs = files.items() if isinstance(files, Mapping) else files
    for name, value in pairs:
        filename, content, content_type = _file_part(value)
        part(
            f'name="{quoted(name)}"; filename="{quoted(filename)}"',
            bytes(content),
            content_type or "application/octet-stream",
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class _ResponseHeaders(Message):
    def get_list(self, name: str, split_commas: bool = False) -> list[str]:
        values = self.get_all(name, [])
        if split_commas:
            return [item.strip() for value in values for item in value.split(",")]
        return values

    def multi_items(self):
        return [(key.lower(), value) for key, value in self.items()]


class _LiveBody:
    """Own one private connection after the server has sent the headers."""

    def __init__(self, connection, raw, active):
        self.connection = connection
        self.raw = raw
        self.active = active

    def close(self):
        if self.active.closed:
            return
        self.active.closed = True
        self.active.error = None
        sock = self.connection.sock
        if sock is not None and not self.raw.isclosed():
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        try:
            self.raw.close()
        finally:
            self.connection.close()

    def chunks(self):
        try:
            while chunk := self.raw.read1(65536):
                yield chunk
            if self.raw.length and not self.active.closed:
                raise http.client.IncompleteRead(b"", self.raw.length)
        except (OSError, http.client.HTTPException):
            if self.active.error is not None:
                raise self.active.error from None
            raise
        if self.active.error is not None:
            raise self.active.error


class TestResponse:
    """A buffered reply, or an incremental response from TestClient.stream()."""

    __test__ = False  # Not a pytest test class.

    def __init__(
        self,
        method: str,
        url: str,
        status_code: int,
        reason: str,
        headers: Message,
        content: bytes | _LiveBody,
        history: list[TestResponse],
    ) -> None:
        self.method = method
        self.url = URL(url)
        self.status_code = status_code
        self.reason_phrase = reason
        self.headers = _ResponseHeaders()
        for key, value in headers.items():
            self.headers[key] = value
        self._content = content if isinstance(content, bytes) else None
        self.is_closed = self.is_stream_consumed = self._content is not None
        if isinstance(content, _LiveBody):
            self._body = content
            self._finalize = weakref.finalize(self, content.close)
        self.history = history
        self.extensions = {}
        self.request = None

    @property
    def content(self):
        if self._content is None:
            raise RuntimeError(
                "call read() before accessing streaming response content"
            )
        return self._content

    def close(self):
        if not self.is_closed:
            self.is_closed = True
            self._finalize()

    @property
    def encoding(self) -> str:
        return self.headers.get_content_charset() or "utf-8"

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding, errors="replace")

    def json(self, **kwargs) -> Any:
        return _json.loads(self.content, **kwargs)

    def read(self) -> bytes:
        if self._content is None:
            self._content = b"".join(self.iter_bytes())
        return self._content

    def iter_bytes(self, chunk_size: int | None = None):
        if self._content is not None:
            yield from _chunks(self._content, chunk_size)
            return
        if self.is_closed or self.is_stream_consumed:
            raise RuntimeError("the response stream is closed or already consumed")
        self.is_stream_consumed = True
        try:
            yield from _rechunk(self._body.chunks(), chunk_size, b"")
        finally:
            self.close()

    def iter_text(self, chunk_size: int | None = None):
        decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")

        def decoded():
            for chunk in self.iter_bytes():
                yield decoder.decode(chunk)
            yield decoder.decode(b"", final=True)

        yield from _rechunk(decoded(), chunk_size, "")

    def iter_lines(self, max_line_length: int | None = 1_048_576):
        pending = ""
        for chunk in self.iter_text():
            # splitlines recognises Unicode separators. Keep CR until the
            # next chunk so a CRLF across a read boundary counts only once.
            parts = (pending + chunk).splitlines(keepends=True)
            pending = ""
            for index, part in enumerate(parts):
                line = part.splitlines()[0]
                if max_line_length is not None and len(line) > max_line_length:
                    self.close()
                    raise ValueError("response line exceeds max_line_length")
                if index == len(parts) - 1 and (
                    len(line) == len(part) or part.endswith("\r")
                ):
                    pending = part
                else:
                    yield line
        if pending:
            yield pending.splitlines()[0]

    @property
    def is_informational(self) -> bool:
        return 100 <= self.status_code < 200

    @property
    def is_client_error(self) -> bool:
        return 400 <= self.status_code < 500

    @property
    def is_server_error(self) -> bool:
        return 500 <= self.status_code < 600

    @property
    def is_error(self) -> bool:
        return self.is_client_error or self.is_server_error

    @property
    def has_redirect_location(self) -> bool:
        return self.status_code in _REDIRECTS and "location" in self.headers

    @property
    def cookies(self) -> dict[str, str]:
        jar: dict[str, str] = {}
        for value in self.headers.get_all("set-cookie") or ():
            parsed = SimpleCookie()
            parsed.load(value)
            for name, morsel in parsed.items():
                jar[name] = morsel.value
        return jar

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def is_redirect(self) -> bool:
        return self.status_code in _REDIRECTS and "location" in self.headers

    def raise_for_status(self) -> TestResponse:
        if self.status_code >= 400:
            raise AssertionError(
                f"{self.method} {self.url} returned {self.status_code}: "
                f"{self.text[:200] if self._content is not None else self.reason_phrase}"
            )
        return self

    def __repr__(self) -> str:
        return f"<TestResponse [{self.status_code}]>"


def _rechunk(chunks, size, empty):
    if size is None:
        yield from filter(None, chunks)
        return
    if type(size) is not int or size <= 0:
        raise ValueError("chunk_size must be a positive integer")
    pending = []
    length = 0
    for chunk in chunks:
        for offset in range(0, len(chunk), size):
            part = chunk[offset : offset + size]
            take = min(size - length, len(part))
            pending.append(part[:take])
            length += take
            if length == size:
                yield empty.join(pending)
                pending = [part[take:]]
                length = len(part) - take
    if length:
        yield empty.join(pending)


def _chunks(content, size):
    if size is None:
        size = len(content) or 1
    if type(size) is not int or size <= 0:
        raise ValueError("chunk_size must be a positive integer")
    for offset in range(0, len(content), size):
        yield content[offset : offset + size]


def _early_response(connection, error):
    """Read a response the server sent before it stopped reading the body."""
    try:
        raw = connection.getresponse()
    except (OSError, http.client.HTTPException):
        raise error from None
    raw.will_close = True
    return raw


def _request_on_socket(connection, method, target, body, headers):
    try:
        connection.request(method, target, body=body, headers=headers)
    except _STALE as error:
        # The server may send a 413 and close before reading the entire body.
        return _early_response(connection, error)
    return connection.getresponse()


def _peer_closed(connection: http.client.HTTPConnection) -> bool:
    """Whether an idle kept-alive socket was closed by the server."""
    sock = connection.sock
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return True
    # An idle HTTP connection has nothing to read unless the peer closed it.
    return bool(readable)


class Cookies(MutableMapping[str, str]):
    """The client's cookie jar, scoped by domain, path and Secure like a browser.

    Reading by name returns the most specific cookie with that name; setting
    one stores it for the client's host and every path, and deleting a name
    removes it from every scope.
    """

    def __init__(self, host: str) -> None:
        self.jar = http.cookiejar.CookieJar()
        self._name = host
        # The stdlib jar files host-only cookies for a dotless host under
        # "<host>.local", so cookies set here must use the same key.
        self._host = host if "." in host else f"{host}.local"

    def _named(self, name: str) -> list[http.cookiejar.Cookie]:
        found = [cookie for cookie in self.jar if cookie.name == name]
        return sorted(found, key=lambda cookie: len(cookie.path), reverse=True)

    def __getitem__(self, name: str) -> str:
        found = self._named(name)
        if not found:
            raise KeyError(name)
        return found[0].value or ""

    def __setitem__(self, name: str, value: str) -> None:
        self.jar.set_cookie(
            http.cookiejar.Cookie(
                0, name, str(value), None, False, self._host, False, False,
                "/", True, False, None, False, None, None, {},
            )
        )  # fmt: skip

    def set(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
        """Store a cookie for the client's host and every path.

        ``domain`` and ``path`` are httpx's parameters. A cookie set here is
        always sent with every request the client makes, so only their
        defaults (or the client's own host) are accepted.
        """
        if domain not in ("", self._name):
            raise ValueError(
                "TestClient cookies are stored for the client's own host; a"
                f" cookie cannot be set for domain {domain!r}"
            )
        if path != "/":
            raise ValueError(
                "TestClient cookies are stored for every path; a cookie"
                f" cannot be set for path {path!r}"
            )
        self[name] = value

    def __delitem__(self, name: str) -> None:
        found = self._named(name)
        if not found:
            raise KeyError(name)
        for cookie in found:
            self.jar.clear(cookie.domain, cookie.path, cookie.name)

    def __iter__(self) -> Iterator[str]:
        return iter(dict.fromkeys(cookie.name for cookie in self.jar))

    def __len__(self) -> int:
        return len(dict.fromkeys(cookie.name for cookie in self.jar))

    def __repr__(self) -> str:
        return f"<Cookies {dict(self)!r}>"


class _Received:
    """The response shape ``CookieJar.extract_cookies`` reads."""

    def __init__(self, headers: Message) -> None:
        self._headers = headers

    def info(self) -> Message:
        return self._headers


class _RequestHeaders(MutableMapping[str, str]):
    """Case-insensitive header pairs supporting both Mapping and repeated keys."""

    def __init__(self, pairs: Iterable[tuple[str, str]] = ()) -> None:
        self._pairs: list[tuple[str, str]] = [
            (name.lower(), str(value)) for name, value in pairs
        ]

    def update_from(
        self, headers: Mapping[str, str] | Iterable[tuple[str, str]] | None
    ) -> None:
        if not headers:
            return
        items = list(headers.items()) if isinstance(headers, Mapping) else list(headers)
        overridden = {name.lower() for name, _ in items}
        self._pairs = [
            (name, value) for name, value in self._pairs if name not in overridden
        ]
        self._pairs.extend((name.lower(), str(value)) for name, value in items)

    def __len__(self):
        return len(self._pairs)

    def __getitem__(self, name):
        items = self.get_list(name)
        if not items:
            raise KeyError(name)
        return ", ".join(items)

    def __delitem__(self, name):
        if name not in self:
            raise KeyError(name)
        self._pairs = [(k, v) for k, v in self._pairs if k != name.lower()]

    def get_list(self, name):
        return [v for k, v in self._pairs if k == name.lower()]

    def multi_items(self):
        return self.items()

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        target = name.lower()
        return any(key == target for key, _ in self._pairs)

    def __setitem__(self, name: str, value: str) -> None:
        target = name.lower()
        self._pairs = [(k, v) for k, v in self._pairs if k != target]
        self._pairs.append((target, str(value)))

    def copy(self) -> _RequestHeaders:
        clone = _RequestHeaders()
        clone._pairs = list(self._pairs)
        return clone

    def __iter__(self) -> Iterator[str]:
        return (name for name, _ in self._pairs)

    def items(self) -> list[tuple[str, str]]:
        return list(self._pairs)


def _drain(fd: int) -> None:
    try:
        while os.read(fd, 4096):
            pass
    finally:
        os.close(fd)


def _basic_auth(headers, auth):
    if auth is None:
        return
    if (
        not isinstance(auth, tuple)
        or len(auth) != 2
        or not all(isinstance(part, (str, bytes)) for part in auth)
    ):
        raise TypeError("TestClient auth must be a (username, password) tuple or None")
    value = b":".join(part.encode() if isinstance(part, str) else part for part in auth)
    headers["authorization"] = "Basic " + base64.b64encode(value).decode("ascii")


def _request_body(request_headers, json, content, data, files):
    if sum(value is not None for value in (content, data)) + (json is not _MISSING) > 1:
        raise ValueError("pass at most one of json, content and data")
    if files is not None and (content is not None or json is not _MISSING):
        raise ValueError("files combine only with data, not json or content")
    body: bytes | None = None
    if json is not _MISSING:
        body = _json.dumps(json, separators=(",", ":")).encode()
        request_headers.setdefault("content-type", "application/json")
    elif files is not None:
        body, content_type = _multipart(data or {}, files)
        request_headers["content-type"] = content_type
    elif data is not None:
        body = urllib.parse.urlencode(data, doseq=True).encode()
        request_headers.setdefault("content-type", "application/x-www-form-urlencoded")
    elif content is not None:
        body = content.encode() if isinstance(content, str) else bytes(content)
    return body


_TIMEOUT_KEYS = ("connect", "read", "write", "pool")


def _socket_timeout(extensions, default):
    # Keep custom metadata on the request. This transport has one socket
    # timeout and cannot honor HTTPX's network-specific hooks.
    for key in ("trace", "sni_hostname", "target"):
        if key in extensions:
            raise ValueError(f"unsupported TestClient transport extension: {key}")
    phases = extensions.setdefault("timeout", dict.fromkeys(_TIMEOUT_KEYS, default))
    if (
        not isinstance(phases, Mapping)
        or not phases
        or set(phases) - set(_TIMEOUT_KEYS)
    ):
        raise ValueError("timeout extension must specify HTTPX timeout phases")
    timeout = next(iter(phases.values()))
    if not all(value == timeout for value in phases.values()):
        raise ValueError("TestClient supports a single timeout for all phases")
    return timeout


class _PreparedRequest:
    """A mutable HTTP request. The body, URL and cookies are prepared once."""

    def __init__(self, method, url, headers, body, extensions):
        self.method = method.upper()
        self.url = URL(url)
        self.headers = headers
        self.content = body if body is not None else b""
        self.extensions = extensions
        if body is not None or self.method in ("POST", "PUT", "PATCH"):
            self.headers["content-length"] = str(len(self.content))

    def read(self):
        return self.content


class _ClientContext:
    """Metadata belongs to one private server and its current HTTP exchange."""

    def __init__(self, app, root_path, client, raise_server_exceptions):
        from .application import _documentation_url

        if not isinstance(root_path, str):
            raise TypeError("root_path must be a string")
        root = root_path.rstrip("/")
        self.root = _documentation_url(root) if root and not app.root_path else ""
        if type(raise_server_exceptions) is not bool:
            raise TypeError("raise_server_exceptions must be a boolean")
        self.raise_errors = raise_server_exceptions
        self.active = None
        if client is not None and (
            not isinstance(client, tuple)
            or len(client) != 2
            or not isinstance(client[0], str)
            or not client[0]
            or type(client[1]) is not int
            or not 0 <= client[1] <= 65535
        ):
            raise ValueError("client must be a (host, port) tuple")
        self.client = client

    def bind(self, request, *, websocket=False):
        if self.client is not None:
            request._client = Address(*self.client)
        if self.root:
            request._testclient_root = self.root
        active = self.active
        if active is not None and not websocket:
            if active.https:
                request.scheme = "https"
            if active.prefixed:
                request.path = self.root + request.path
            if self.raise_errors:
                request._testclient_exchange = active

    @contextmanager
    def exchange(self, origin, target):
        path = target.partition("?")[0]
        prefixed = bool(
            self.root and (path == self.root or path.startswith(self.root + "/"))
        )
        active = self.active = types.SimpleNamespace(
            https=origin.startswith("https://"),
            error=None,
            prefixed=prefixed,
            closed=False,
            streaming=False,
        )
        try:
            yield "/" + target[len(self.root) :].lstrip("/") if prefixed else target
        except (OSError, http.client.HTTPException):
            if active.error is not None:
                raise active.error from None
            raise
        else:
            if not active.streaming and active.error is not None:
                raise active.error
        finally:
            self.active = None
            if not active.streaming:
                active.closed = True
                active.error = None

    def prepare(self, app, routes):
        if self.raise_errors:
            for route in routes:
                if route["kind"] == "python":
                    route["needs_request"] = True
        if not self.root:
            return
        assets = {route["path"]: route for route in routes if route["kind"] == "static"}
        for prefix, owner in [("", app), *app._mount_tree()]:
            if owner.openapi_url is None:
                continue
            self._prepare_docs(owner, prefix, assets)

    def _prepare_docs(self, owner, prefix, assets):
        from ._docs import _pages
        from .openapi import encode_document

        root = self.root + prefix
        schema = assets[prefix + owner.openapi_url]
        document = _json.loads(schema["content"])
        if prefix:
            document["servers"] = [{"url": root}]
        elif owner.root_path_in_servers and not any(
            server.get("url") == root for server in document.get("servers", ())
        ):
            document.setdefault("servers", []).insert(0, {"url": root})
        schema["content"] = encode_document(document)
        for path, content in _pages(owner, root):
            assets[prefix + path]["content"] = content


class TestClient:
    """Send requests to an application served in this process.

    ``base_url`` sets the Host header and the URL that relative paths resolve
    against; add its host to ``allowed_hosts`` when the app restricts hosts.
    Cookies set by responses are kept and sent on later requests whose path,
    domain and scheme match, as a browser would; ``Secure`` cookies need an
    ``https`` base URL. Redirects to the same host are followed unless
    ``follow_redirects=False``. Keyword arguments in ``server_options`` are
    passed to the server like ``App.run`` limits, for example
    ``{"max_body_size": 4096}``. ``app.dependency_overrides`` take effect when
    the client starts. The root_path and client=(host, port) options set the
    simulated proxy prefix and peer for this server. raise_server_exceptions
    propagates unhandled HTTP errors to the test when enabled. The default
    returns the server's HTTP response. auth=(username, password) supplies
    HTTP Basic authentication to requests.
    """

    __test__ = False  # Not a pytest test class.

    def __init__(
        self,
        app,
        base_url: str = "http://testserver",
        raise_server_exceptions: bool = False,
        root_path: str = "",
        backend: str | None = None,
        backend_options: Mapping[str, Any] | None = None,
        *,
        client: tuple[str, int] | None = None,
        auth: tuple[str | bytes, str | bytes] | None = None,
        headers: Mapping[str, str] | None = None,
        cookies: Mapping[str, str] | None = None,
        follow_redirects: bool = True,
        timeout: float = 30.0,
        server_options: Mapping[str, Any] | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("base_url must be an absolute http(s) URL")
        self.app = app
        self.base_url = base_url.rstrip("/")
        self._host = parsed.netloc
        self._origin = f"{parsed.scheme}://{parsed.netloc}"
        self._prefix = parsed.path.rstrip("/")
        self.headers: dict[str, str] = dict(headers or {})
        self.cookies = Cookies(parsed.hostname or "testserver")
        self.cookies.update(cookies or {})
        self.follow_redirects = follow_redirects
        self.timeout = timeout
        self._options = dict(server_options or {})
        if backend not in (None, "asyncio") or backend_options:
            raise ValueError(
                "TestClient supports backend='asyncio' without backend_options"
            )
        if backend == "asyncio":
            self._options["event_loop"] = "asyncio"
        self.auth = auth
        self._context = _ClientContext(app, root_path, client, raise_server_exceptions)
        for reserved in (
            "host",
            "port",
            "listener_fd",
            "ready_fd",
            "max_requests",
            "_testclient_https",
            "_testclient",
        ):
            if reserved in self._options:
                raise ValueError(f"server_options cannot set {reserved}")
        self._lock = threading.Lock()
        self._streams = weakref.WeakSet()
        self._connection: http.client.HTTPConnection | None = None
        self._thread: threading.Thread | None = None
        self._stop: socket.socket | None = None
        self._port: int | None = None
        self._error: BaseException | None = None

    # Lifecycle -----------------------------------------------------------

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def start(self) -> None:
        """Run lifespan startup and begin serving; ``with`` calls this."""
        if self._thread is not None:
            return
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1024)
        self._port = listener.getsockname()[1]
        stop, server_end = socket.socketpair()
        # The native server writes "1" here once it accepts connections, and
        # the worker writes heartbeats; EOF means the server thread finished.
        ready_read, ready_write = os.pipe()

        def serve() -> None:
            try:
                self.app._run(
                    **self._options,
                    host="127.0.0.1",
                    port=self._port,
                    listener_fd=listener.fileno(),
                    ready_fd=ready_write,
                    shutdown_fd=server_end.fileno(),
                    _testclient=self._context,
                )
            except BaseException as error:  # noqa: BLE001 -- Reported to the caller.
                self._error = error
            finally:
                listener.close()
                server_end.close()
                os.close(ready_write)

        self._stop = stop
        self._thread = threading.Thread(
            target=serve, name="bessemer-testclient", daemon=True
        )
        self._thread.start()
        ready = False
        while not ready:
            chunk = os.read(ready_read, 64)
            if not chunk:
                break
            ready = b"1" in chunk
        if not ready:
            os.close(ready_read)
            self._thread.join()
            self._thread = None
            self._stop = None
            stop.close()
            error, self._error = self._error, None
            raise error or RuntimeError("the server stopped before it was ready")
        # Keep draining heartbeats so the worker never sees a closed channel.
        threading.Thread(
            target=_drain, args=(ready_read,), name="bessemer-testclient-ready",
            daemon=True,
        ).start()  # fmt: skip

    def close(self) -> None:
        """Stop serving and run lifespan shutdown."""
        with self._lock:
            for response in list(self._streams):
                response.close()
            if self._connection is not None:
                self._connection.close()
                self._connection = None
        if self._thread is None:
            return
        assert self._stop is not None
        try:
            self._stop.sendall(b"x")
        except OSError:
            pass
        self._thread.join()
        self._stop.close()
        self._thread = None
        self._stop = None
        if self._error is not None:
            error, self._error = self._error, None
            raise error

    # Requests ------------------------------------------------------------

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | Iterable[tuple[str, Any]] | None = None,
        headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        cookies: Mapping[str, str] | None = None,
        auth: Any = _MISSING,
        json: Any = _MISSING,
        content: bytes | str | None = None,
        data: Mapping[str, Any] | None = None,
        files: Mapping[str, Any] | Iterable[tuple[str, Any]] | None = None,
        follow_redirects: bool | None = None,
        timeout: float | None = None,
        extensions: Mapping[str, Any] | None = None,
    ) -> TestResponse:
        if self._thread is None:
            raise RuntimeError(
                "TestClient is not running; use it as a context manager or call start()"
            )
        request = self.build_request(
            method,
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            json=json,
            content=content,
            data=data,
            files=files,
            timeout=timeout,
            extensions=extensions,
        )
        return self.send(request, auth=auth, follow_redirects=follow_redirects)

    def build_request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | Iterable[tuple[str, Any]] | None = None,
        headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        cookies: Mapping[str, str] | None = None,
        json: Any = _MISSING,
        content: bytes | str | None = None,
        data: Mapping[str, Any] | None = None,
        files: Mapping[str, Any] | Iterable[tuple[str, Any]] | None = None,
        timeout: float | None = None,
        extensions: Mapping[str, Any] | None = None,
    ) -> _PreparedRequest:
        origin, target = self._target(str(url), params)
        merged = _RequestHeaders(self.headers.items())
        merged.update_from(headers)
        merged.setdefault("host", self._host)
        cookie = self._cookie_header(origin, target, cookies)
        if cookie is not None:
            merged["cookie"] = cookie
        body = _request_body(merged, json, content, data, files)
        metadata = dict(extensions or {})
        _socket_timeout(metadata, self.timeout if timeout is None else timeout)
        return _PreparedRequest(method, origin + target, merged, body, metadata)

    def send(
        self, request, *, stream=False, auth=_MISSING, follow_redirects=None
    ) -> TestResponse:
        """Send a prepared request on the private listener, including HTTPX requests.

        With stream=True the caller owns the connection until the reply is read
        or closed. Use stream() to close automatically on early exit.
        """
        if self._thread is None:
            raise RuntimeError(
                "TestClient is not running; use it as a context manager or call start()"
            )
        timeout = _socket_timeout(request.extensions, self.timeout)
        follow = self.follow_redirects if follow_redirects is None else follow_redirects
        history: list[TestResponse] = []
        while True:
            origin, target = self._target(str(request.url), None)
            if not history:
                _basic_auth(request.headers, self.auth if auth is _MISSING else auth)
            headers = _RequestHeaders(request.headers.multi_items())
            body = request.read() or None
            response = self._send(
                request.method, origin, target, headers, body, timeout, history, stream
            )
            response.request = request
            if not follow or not response.is_redirect or len(history) >= 20:
                return response
            destination = self._redirect(response, headers)
            if destination is None:
                return response
            response.read()
            history.append(response)
            request = self._redirect_request(
                request, headers, body, response.status_code, destination
            )

    def _redirect_request(self, request, headers, body, status, destination):
        method = request.method
        origin, target = destination
        headers.pop("cookie", None)
        cookie = self._cookie_header(origin, target, None)
        if cookie is not None:
            headers["cookie"] = cookie
        if status == 303 or (status in (301, 302) and method == "POST"):
            method, body = "GET", None
            for name in ("content-type", "content-length", "transfer-encoding"):
                headers.pop(name, None)
        return _PreparedRequest(
            method, origin + target, headers, body, request.extensions.copy()
        )

    def _redirect(self, response, headers):
        try:
            location = urllib.parse.urljoin(response.url, response.headers["location"])
            parsed = urllib.parse.urlsplit(location)
        except BaseException:
            response.close()
            raise
        if parsed.netloc != self._host or parsed.scheme not in ("http", "https"):
            return None  # Never leave the application under test.
        if parsed.scheme == "http" and response.url.scheme == "https":
            headers.pop("authorization", None)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        target = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        return origin, target

    @contextmanager
    def stream(self, method: str, url: str, **kwargs):
        """Read a response incrementally and close it on scope exit."""
        auth = kwargs.pop("auth", _MISSING)
        follow = kwargs.pop("follow_redirects", None)
        request = self.build_request(method, url, **kwargs)
        response = self.send(request, stream=True, auth=auth, follow_redirects=follow)
        try:
            yield response
        finally:
            response.close()

    @contextmanager
    def sse(
        self, url, *, method="GET", headers=None, max_event_size=1_048_576, **kwargs
    ):
        """Decode incremental server-sent events with optional HTTPX2."""
        from httpx2 import EventSource

        merged = _RequestHeaders(
            [("accept", "text/event-stream"), ("cache-control", "no-store")]
        )
        merged.update_from(headers)
        with self.stream(method, url, headers=merged.items(), **kwargs) as response:
            yield EventSource(response, max_event_size=max_event_size)

    def query(self, url: str, **kwargs) -> TestResponse:
        return self.request("QUERY", url, **kwargs)

    def get(self, url: str, **kwargs) -> TestResponse:
        return self.request("GET", url, **kwargs)

    def head(self, url: str, **kwargs) -> TestResponse:
        return self.request("HEAD", url, **kwargs)

    def options(self, url: str, **kwargs) -> TestResponse:
        return self.request("OPTIONS", url, **kwargs)

    def post(self, url: str, **kwargs) -> TestResponse:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs) -> TestResponse:
        return self.request("PUT", url, **kwargs)

    def patch(self, url: str, **kwargs) -> TestResponse:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs) -> TestResponse:
        return self.request("DELETE", url, **kwargs)

    def websocket_connect(
        self,
        url: str,
        *,
        subprotocols: Iterable[str] | None = None,
        headers: Mapping[str, str] | None = None,
        cookies: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | Iterable[tuple[str, Any]] | None = None,
        timeout: float | None = None,
    ) -> WebSocketTestSession:
        """Open a WebSocket session to the application, as in Starlette.

        The handshake goes through the real native server on its own
        connection, with the client's default headers and cookies. A
        handshake the application refuses raises ``WebSocketDenied``, which
        carries the HTTP response. Use the session as a context manager so
        it is closed afterwards.
        """
        if self._thread is None:
            raise RuntimeError(
                "TestClient is not running; use it as a context manager "
                "(with TestClient(app) as client: ...) or call start()"
            )
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme in ("ws", "wss"):
            scheme = "https" if parsed.scheme == "wss" else "http"
            url = urllib.parse.urlunsplit((scheme, *parsed[1:]))
        origin, target = self._target(url, params)
        request_headers = _RequestHeaders(self.headers.items())
        request_headers.update_from(headers)
        _basic_auth(request_headers, self.auth)
        cookie = self._cookie_header(origin, target, cookies)
        if cookie is not None:
            request_headers["cookie"] = cookie
        if subprotocols is not None:
            if isinstance(subprotocols, str):
                raise TypeError("subprotocols must be an iterable of strings")
            request_headers["sec-websocket-protocol"] = ", ".join(subprotocols)
        return WebSocketTestSession(
            self._port,
            self._host,
            origin + target,
            target,
            dict(request_headers.items()),
            self.timeout if timeout is None else timeout,
        )

    # Internals -----------------------------------------------------------

    def _target(self, url: str, params) -> tuple[str, str]:
        """The request's origin, scheme included, and its origin-form target."""
        origin = self._origin
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme or parsed.netloc:
            if parsed.netloc != self._host or parsed.scheme not in ("http", "https"):
                raise ValueError("TestClient only sends requests to its base_url host")
            origin = f"{parsed.scheme}://{parsed.netloc}"
            path = parsed.path
        else:
            path = self._prefix + ("/" + url.lstrip("/") if url else "/")
            parsed = urllib.parse.urlsplit(path)
            path = parsed.path
        query = parsed.query
        if params:
            extra = urllib.parse.urlencode(
                list(params.items()) if isinstance(params, Mapping) else list(params),
                doseq=True,
            )
            query = f"{query}&{extra}" if query else extra
        return origin, urllib.parse.urlunsplit(("", "", path or "/", query, ""))

    def _cookie_header(self, origin, target, cookies) -> str | None:
        scoped = urllib.request.Request(origin + target)
        self.cookies.jar.add_cookie_header(scoped)
        pairs = [
            tuple(pair.split("=", 1)) if "=" in pair else (pair, "")
            for pair in filter(None, (scoped.get_header("Cookie") or "").split("; "))
        ]
        if cookies:
            pairs = [(name, value) for name, value in pairs if name not in cookies]
            pairs.extend(cookies.items())
        if not pairs:
            return None
        return "; ".join(f"{name}={value}" for name, value in pairs)

    def _connect(self, timeout):
        connection = self._connection
        if connection is not None and _peer_closed(connection):
            connection.close()
            connection = self._connection = None
        effective = timeout
        if connection is None:
            self._connection = http.client.HTTPConnection(
                "127.0.0.1", self._port, timeout=effective
            )
            return self._connection, True
        connection.timeout = effective
        if connection.sock is not None:
            connection.sock.settimeout(effective)
        return connection, False

    def _transmit(self, method, target, body, headers, timeout):
        for attempt in (0, 1):
            connection, fresh = self._connect(timeout)
            try:
                raw = _request_on_socket(connection, method, target, body, headers)
                content = raw.read()
            except _STALE:
                connection.close()
                self._connection = None
                if fresh or attempt or method.upper() not in _IDEMPOTENT:
                    raise
                if self._context.active.error is not None:
                    raise  # A handler failed, so the request already reached the app.
                continue  # A kept-alive connection the server had closed.
            except BaseException:
                connection.close()
                self._connection = None
                raise
            if raw.will_close:
                connection.close()
                self._connection = None
            return raw, content

    def _open_stream(self, method, target, body, headers, timeout):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self._port, timeout=timeout
        )
        try:
            raw = _request_on_socket(connection, method, target, body, headers)
            active = self._context.active
            if raw.status >= 500 and active.error is not None:
                raise active.error
            active.streaming = True
            return raw, _LiveBody(connection, raw, active)
        except BaseException:
            connection.close()
            raise

    def _send(self, method, origin, target, headers, body, timeout, history, stream):
        headers.setdefault("host", self._host)
        if "transfer-encoding" in headers:
            raise ValueError("TestClient sends buffered request bodies only")
        if body is not None:
            headers["content-length"] = str(len(body))
        transmit = self._open_stream if stream else self._transmit
        with self._lock, self._context.exchange(origin, target) as wire_target:
            raw, content = transmit(method, wire_target, body, headers, timeout)
            try:
                response = TestResponse(
                    method,
                    origin + target,
                    raw.status,
                    raw.reason,
                    raw.headers,
                    content,
                    list(history),
                )
                if stream:
                    self._streams.add(response)
                self.cookies.jar.extract_cookies(
                    _Received(response.headers),
                    urllib.request.Request(origin + target, method=method),
                )
            except BaseException:
                if stream:
                    content.close()
                raise
        return response


_WEBSOCKET_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_TEXT, _BINARY, _CLOSE, _PING, _PONG = 0x1, 0x2, 0x8, 0x9, 0xA


class WebSocketDenied(WebSocketDisconnect):
    """The application refused the WebSocket handshake with an HTTP response.

    It is a ``WebSocketDisconnect`` with code 1008, so tests written for
    either kind of refusal catch it; ``response`` holds the HTTP response.
    """

    def __init__(self, response: TestResponse) -> None:
        super().__init__(1008, f"HTTP {response.status_code}")
        self.response = response


class WebSocketTestSession:
    """A client WebSocket connection to the application under test.

    Messages are whole: fragmented messages are reassembled and pings are
    answered. Receiving after the application closes raises
    ``WebSocketDisconnect`` with its close code and reason.
    """

    __test__ = False

    def __init__(self, port, host, url, target, headers, timeout) -> None:
        self._socket = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self._closed = False
        self._close_sent = False
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            lines = [
                f"GET {target} HTTP/1.1",
                f"Host: {host}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
            ]
            reserved = {
                "host",
                "upgrade",
                "connection",
                "sec-websocket-key",
                "sec-websocket-version",
            }
            lines += [
                f"{name}: {value}"
                for name, value in headers.items()
                if name not in reserved
            ]
            self._socket.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            # Reads go through our own buffer, never a socket file: a timed
            # out receive leaves partial frames buffered for the next call.
            self._buffer = bytearray()
            self._fragments: list[bytes] = []
            self._fragment_opcode: int | None = None
            end = -1
            while end < 0:
                if not self._fill(len(self._buffer) + 1):
                    raise RuntimeError("the server closed the handshake")
                end = self._buffer.find(b"\r\n\r\n")
                if len(self._buffer) > 65536 and end < 0:
                    raise RuntimeError("the handshake response is too large")
            head = bytes(self._buffer[: end + 4])
            del self._buffer[: end + 4]
            status_line, _, header_block = head.partition(b"\r\n")
            status_line = status_line.decode("latin-1")
            parts = status_line.split(" ", 2)
            if len(parts) < 2 or not parts[1].isdigit():
                raise RuntimeError(f"invalid handshake response: {status_line!r}")
            status = int(parts[1])
            reason = parts[2].strip() if len(parts) > 2 else ""
            response_headers = http.client.parse_headers(io.BytesIO(header_block))
            if status != 101:
                length = int(response_headers.get("content-length") or 0)
                self._fill(length)
                content = bytes(self._buffer[:length])
                response = TestResponse(
                    "GET", url, status, reason, response_headers, content, []
                )
                raise WebSocketDenied(response)
            raw = types.SimpleNamespace(headers=response_headers)
            expected = base64.b64encode(
                hashlib.sha1(key.encode() + _WEBSOCKET_GUID).digest()
            ).decode()
            if raw.headers.get("sec-websocket-accept") != expected:
                raise RuntimeError("the server sent an invalid WebSocket accept key")
            self.headers = raw.headers
            self.extra_headers = [
                (k.lower().encode("latin-1"), v.encode("latin-1"))
                for k, v in response_headers.items()
            ]
            self.accepted_subprotocol = raw.headers.get("sec-websocket-protocol")
        except BaseException:
            self._socket.close()
            self._closed = True
            raise

    # Context management --------------------------------------------------

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # Sending ---------------------------------------------------------------

    def send_text(self, data: str) -> None:
        self._send_frame(_TEXT, data.encode("utf-8"))

    def send_bytes(self, data: bytes) -> None:
        self._send_frame(_BINARY, bytes(data))

    def send_json(self, data: Any, mode: str = "text") -> None:
        encoded = _json.dumps(data, separators=(",", ":"))
        if mode == "text":
            self.send_text(encoded)
        elif mode == "binary":
            self.send_bytes(encoded.encode("utf-8"))
        else:
            raise ValueError('mode must be "text" or "binary"')

    def close(self, code: int = 1000, reason: str = "") -> None:
        """Send a close frame, wait briefly for the reply, and disconnect."""
        if self._closed:
            return
        try:
            if not self._close_sent:
                self._send_close(code, reason)
            # Read until the server's close frame or EOF so it sees a clean
            # close rather than a reset.
            while True:
                header, _ = self._read_frame()
                if header is None or header & 0x0F == _CLOSE:
                    break
        except (OSError, ValueError):
            pass
        finally:
            self._closed = True
            self._socket.close()

    # Receiving -------------------------------------------------------------

    def receive(self) -> str | bytes:
        """The next whole message: ``str`` for text and ``bytes`` for binary."""
        if self._closed:
            raise RuntimeError("the WebSocket session is closed")
        opcode, payload = self._read_message()
        if opcode == _TEXT:
            return payload.decode("utf-8")
        if opcode == _BINARY:
            return payload
        # A close frame (or a lost connection) ends the session.
        code, reason = 1006, ""
        if opcode == _CLOSE:
            code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
            reason = payload[2:].decode("utf-8", "replace")
            if not self._close_sent:
                try:
                    self._send_close(code if code not in (1005, 1006) else 1000)
                except OSError:
                    pass
        self._closed = True
        self._socket.close()
        raise WebSocketDisconnect(code, reason)

    def receive_text(self) -> str:
        message = self.receive()
        if not isinstance(message, str):
            raise TypeError("expected a text message, received binary")
        return message

    def receive_bytes(self) -> bytes:
        message = self.receive()
        if not isinstance(message, bytes):
            raise TypeError("expected a binary message, received text")
        return message

    def receive_json(self, mode: str = "text") -> Any:
        if mode == "text":
            return _json.loads(self.receive_text())
        if mode == "binary":
            return _json.loads(self.receive_bytes())
        raise ValueError('mode must be "text" or "binary"')

    # Framing -----------------------------------------------------------

    def _send_close(self, code: int, reason: str = "") -> None:
        self._close_sent = True
        self._send_frame(_CLOSE, struct.pack("!H", code) + reason.encode("utf-8"))

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed or (self._close_sent and opcode != _CLOSE):
            raise RuntimeError("the WebSocket session is closed")
        length = len(payload)
        if length < 126:
            header = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
        elif length < 1 << 16:
            header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
        # Client frames are always masked (RFC 6455, section 5.3).
        mask = os.urandom(4)
        repeated = (mask * (length // 4 + 1))[:length]
        masked = (
            int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")
        ).to_bytes(length, "big")
        self._socket.sendall(header + mask + masked)

    def _fill(self, size: int) -> bool:
        """Buffer at least ``size`` bytes; False at EOF or a lost connection.

        A timeout propagates and keeps what was buffered.
        """
        while len(self._buffer) < size:
            try:
                chunk = self._socket.recv(65536)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                return False  # A lost connection reads as EOF: code 1006.
            if not chunk:
                return False
            self._buffer += chunk
        return True

    def _read_frame(self) -> tuple[int | None, bytes]:
        """One whole frame, consumed only once it has fully arrived."""
        if not self._fill(2):
            return None, b""
        first, second = self._buffer[0], self._buffer[1]
        if second & 0x80:
            raise ValueError("the server sent a masked frame")
        length, offset = second & 0x7F, 2
        if length == 126:
            if not self._fill(4):
                return None, b""
            length, offset = struct.unpack_from("!H", self._buffer, 2)[0], 4
        elif length == 127:
            if not self._fill(10):
                return None, b""
            length, offset = struct.unpack_from("!Q", self._buffer, 2)[0], 10
        if not self._fill(offset + length):
            return None, b""
        payload = bytes(self._buffer[offset : offset + length])
        del self._buffer[: offset + length]
        return first, payload

    def _read_message(self) -> tuple[int | None, bytes]:
        # Fragments live on the session so a timeout mid-message loses none.
        while True:
            header, payload = self._read_frame()
            if header is None:
                return None, b""
            frame_opcode, final = header & 0x0F, bool(header & 0x80)
            if frame_opcode == _PING:
                self._send_frame(_PONG, payload)
                continue
            if frame_opcode == _PONG:
                continue
            if frame_opcode == _CLOSE:
                return _CLOSE, payload
            if frame_opcode != 0:
                self._fragment_opcode = frame_opcode
            self._fragments.append(payload)
            if final:
                opcode, self._fragment_opcode = self._fragment_opcode, None
                message, self._fragments = b"".join(self._fragments), []
                return opcode, message
