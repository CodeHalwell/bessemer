"""Run Bessemer's compiled route plans on the server's asyncio loop."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from contextlib import asynccontextmanager, suppress

from starlette.exceptions import HTTPException as RoutingError
from starlette.middleware.errors import ServerErrorMiddleware
from starlette.middleware.exceptions import ExceptionMiddleware
from starlette.requests import ClientDisconnect as StarletteDisconnect
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, Router, WebSocketRoute
from starlette.staticfiles import StaticFiles

from ._asgi import send_envelope
from ._docs import documentation_routes
from ._host_controls import configure, wrap_middleware
from ._host_inputs import Inputs
from .concurrency import run_in_threadpool
from .request import ClientDisconnect, Request, RequestValidationError
from .responses import HTTPException
from .schema import _call_key
from .websockets import WebSocket
from .worker import Worker, _InvocationControl, _specific_handler


async def _handle(request, exc, plan):
    bound = Request(scope=request.scope, receive=request.receive)
    if plan.kind == "async":
        return await plan.call(bound, exc)
    return await run_in_threadpool(plan.call, bound, exc)


async def _routing_error(request, exc):
    error = HTTPException(exc.status_code, exc.detail, exc.headers)
    plan = _specific_handler(request.app._exception_handlers, error)
    if plan is not None:
        return await _handle(request, error, plan)
    return JSONResponse({"detail": exc.detail}, exc.status_code, exc.headers)


async def _server_error(request, exc):
    handlers = request.app._exception_handlers
    plan = handlers.get(Exception) or handlers.get(500)
    if plan is not None:
        return await _handle(request, exc, plan)
    return JSONResponse({"detail": "Internal Server Error"}, 500)


class Invocation(_InvocationControl):
    def __init__(self):
        self._init_control(asyncio.get_running_loop(), contextvars.copy_context())
        self.pending = []

    def done(self):
        return self._task is not None and self._task.done()

    def _defer_background(self, start, handle):
        self.pending.append(handle)

    async def run(self, coroutine):
        sent = False
        self._task = self._loop.create_task(coroutine, context=self._context)
        try:
            await self._task
            sent = True
        finally:
            await self.finish(sent)

    async def finish(self, sent):
        try:
            while self.pending:
                await asyncio.shield(self.pending[0].start(sent))
                self.pending.pop(0)
        finally:
            for handle in self.pending:
                await handle.close()

    async def watch(self, receive):
        if (await receive())["type"] == "http.disconnect":
            # Both tasks run on this loop. Wake a live receive() before queuing
            # cancellation, but a past poll must never keep an idle stream alive.
            self._disconnected = True
            if self._disconnect_waiter is not None:
                self._resolve_disconnect(self._disconnect_waiter)
            self.cancel()

    async def http(self, coroutine, request, receive):
        request._invocation = self
        watcher = self._loop.create_task(self.watch(receive))
        try:
            await self.run(coroutine)
        except asyncio.CancelledError:
            if not self._disconnected or asyncio.current_task().cancelling():
                raise
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
            await request.close()


async def _read_body(receive, limit):
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body", b"")
        if len(body) + len(chunk) > limit:
            raise RoutingError(413)
        body.extend(chunk)
        if not message.get("more_body", False):
            return bytes(body)


class _Deadline:
    """One admission budget, including user middleware, until response start."""

    def __init__(self, seconds):
        self.start = asyncio.get_running_loop().time()
        self.timer = asyncio.timeout_at(self.start + seconds)

    def tighten(self, seconds):
        expires = self.start + seconds
        if expires <= asyncio.get_running_loop().time():
            raise RoutingError(504)
        if expires < self.timer.when():
            self.timer.reschedule(expires)

    async def run(self, app, scope, receive, send):
        async def deliver(message):
            if self.timer.expired():
                return
            if message["type"] == "http.response.start":
                self.timer.reschedule(None)
            await send(message)

        try:
            async with self.timer:
                await app(scope, receive, deliver)
        except (ClientDisconnect, StarletteDisconnect):
            return
        except TimeoutError:
            if not self.timer.expired():
                raise
        if self.timer.expired():
            request = Request(scope=scope, receive=receive)
            response = await _routing_error(request, RoutingError(504))
            await response(scope, receive, send)


class Endpoint:
    def __init__(self, host, route):
        self.host = host
        self.route = route
        self.plan = route.declaration
        self.inputs = Inputs(self.plan)
        if self.plan["kind"] == "files":
            self.files = StaticFiles(
                directory=self.plan["directory"], html=self.plan["html"]
            )

    async def __call__(self, scope, receive, send):
        scope["endpoint"] = self.route.handler or self
        if self.route.app is not None:
            scope.setdefault("app_root_path", scope.get("root_path", ""))
            scope["app"] = self.route.app
            scope["root_path"] = (
                scope.get("root_path", "") + self.route.app._mount_prefix()
            )
        if scope["type"] == "websocket":
            async with self.host.session() as worker:
                socket = WebSocket(scope=scope, receive=receive, send=send)
                invocation = Invocation()
                await invocation.run(
                    worker._serve_socket(
                        worker._compiled[self.plan["id"]], socket, None, invocation
                    )
                )
            return
        if self.plan["timeout"] is not None:
            scope["bessemer.deadline"].tighten(self.plan["timeout"])
        await self.http(scope, receive, send)

    async def http(self, scope, receive, send):
        limit = min(
            self.plan.get("max_body_size", self.host.max_body_size),
            self.host.max_body_size,
        )
        body = await _read_body(receive, limit)
        if body is None:
            return
        if self.plan["kind"] != "python":
            response = await self.static(scope)
            return await response(scope, receive, send)
        request = Request(scope=scope, send=send)
        request._body = body
        request._scope_body_pending = False
        async with self.host.session() as worker:
            invocation = Invocation()
            await invocation.http(
                self.dispatch(worker, request, invocation, send), request, receive
            )

    async def dispatch(self, worker, request, invocation, send):
        route = worker._compiled[self.plan["id"]]
        inputs = self.inputs if route is self.route else Inputs(route.declaration)
        try:
            arguments = await inputs.bind(request, worker)
        except (HTTPException, RequestValidationError) as exc:
            envelope = await worker._invocation_failed(route, request, exc, invocation)
        else:
            envelope = await worker._invoke_routed(
                self.plan["id"], arguments, invocation, request
            )
        await send_envelope(
            envelope,
            send,
            worker.max_response_size,
            worker._close_stream_shielded,
            worker=worker,
            future=invocation,
            scope=request.scope,
        )

    async def static(self, scope):
        if self.plan["kind"] == "health":
            return JSONResponse({"ok": True})
        if self.plan["kind"] == "files":
            path = scope["path_params"].get("path", "")
            if any(part.startswith(".") for part in path.split("/")):
                raise RoutingError(404)
            response = await self.files.get_response(path or ".", scope)
            if cache := self.plan.get("cache_control"):
                response.headers["cache-control"] = cache
            return response
        return self.documentation(scope.get("root_path", "").rstrip("/"))

    def documentation(self, root):
        app = self.host.app
        content = self.plan["content"]
        if root and root != app.root_path:
            document = app.openapi()
            if app.root_path_in_servers:
                servers = document.get("servers", [])
                if not any(server["url"] == root for server in servers):
                    document = dict(document, servers=[{"url": root}, *servers])
            for route in documentation_routes(app, document, root):
                if route.path == self.plan["path"]:
                    content = route.content
                    break
        return Response(content, media_type=self.plan["content_type"])


def _fallback(route):
    return route.declaration["kind"] == "files" or getattr(
        route.handler, "_bessemer_fallback", False
    )


def _routes(host):
    routes = host.app._served_routes()
    heads = {route.path for route in routes if route.method == "HEAD"}
    ordinary, fallback = [], []
    for index, route in enumerate(host.app._compiled):
        plan = route.declaration
        source = routes[index] if index < len(routes) else None
        path = source.path if source else plan["path"]
        path = path.replace("{*path}", "{path:path}")
        endpoint = Endpoint(host, route)
        name = source.name if source else None
        if plan["kind"] == "websocket":
            ordinary.append(WebSocketRoute(path, endpoint, name=name))
            continue
        entry = Route(path, endpoint, methods=[plan["method"]], name=name)
        if plan["method"] == "GET" and path in heads:
            entry.methods.discard("HEAD")
        if _fallback(route):
            fallback.append(entry)
        else:
            ordinary.append(entry)
    return ordinary + fallback


def _app_dependencies(worker):
    # An override of a child also changes the resource that depends on it.
    # Plans are compiled children first. Keep mounted applications separate.
    resources = {}
    for owner, route in zip(worker._owners, worker._compiled, strict=True):
        signatures = {}
        for plan in route.dependencies:
            if plan.scope == "app":
                children = tuple(
                    signatures[item.dependency]
                    for item in plan.bindings
                    if item.kind == "dependency"
                )
                signatures[plan.id] = (_call_key(plan.call), children)
                resources[id(owner.state), plan.key] = signatures[plan.id]
    return resources


class _Resources:
    def __init__(self, worker):
        self.dependencies = _app_dependencies(worker)
        self.cache = worker._app_dependency_cache
        self.stack = worker._app_dependency_stack
        self.users = 0
        self.context = None

    async def prepare(self, worker):
        async with self.stack:
            await worker._prepare_app_dependencies()
            self.stack = self.stack.pop_all()

    async def close(self):
        await Worker._finish_exit(self.stack, None, context=self.context)


class _Bindings:
    """Keep startup resources and at most one current set of overrides."""

    def __init__(self, owner):
        self.owner = self.worker = owner
        self.original = self.current = _Resources(owner)
        self.context = contextvars.copy_context()
        self.lock = asyncio.Lock()

    async def _prepare(self, worker):
        resources = _Resources(worker)
        if resources.dependencies == self.current.dependencies:
            return self.current
        if resources.dependencies == self.original.dependencies:
            return self.original
        for key, signature in resources.dependencies.items():
            if self.original.dependencies.get(key) == signature:
                resources.cache[key] = self.original.cache[key]
        # Keep request-local state out of application resources. A generator
        # resetting a ContextVar must exit in the same context it entered.
        resources.context = self.context.copy()
        try:
            await asyncio.create_task(
                resources.prepare(worker), context=resources.context
            )
        except BaseException:
            # Cancellation may arrive after prepare() transferred the stack
            # but before this task could publish it as the current binding.
            await resources.close()
            raise
        return resources

    async def _rebind(self):
        worker = Worker(
            self.owner.app,
            event_loop="asyncio",
            _host_loop=self.owner._loop,
            _host_owner=self.owner,
            max_response_size=self.owner.max_response_size,
        )
        previous = self.current
        self.current = await self._prepare(worker)
        worker._app_dependency_cache = self.current.cache
        worker._app_dependency_stack = self.current.stack
        self.worker = worker
        await self._retire(previous)

    async def _retire(self, resources):
        if resources not in (self.current, self.original) and not resources.users:
            await resources.close()

    async def close(self):
        if self.current is not self.original:
            await self.current.close()

    @asynccontextmanager
    async def session(self):
        async with self.lock:
            if self.owner.app.build()._compiled is not self.worker._compiled:
                await self._rebind()
            worker, resources = self.worker, self.current
            resources.users += 1
        try:
            yield worker
        finally:
            resources.users -= 1
            await self._retire(resources)


class ASGIHost:
    def __init__(
        self, app, *, max_in_flight, max_body_size, max_response_size, request_timeout
    ):
        self.app = app.build()
        self.active = None
        self.startup = threading.Lock()
        self.capacity = threading.BoundedSemaphore(max_in_flight)
        self.max_body_size = max_body_size
        self.max_response_size = max_response_size
        self.request_timeout = request_timeout
        router = Router(
            routes=_routes(self),
            redirect_slashes=app.redirect_slashes,
            lifespan=self.lifespan,
        )
        core = ExceptionMiddleware(router, handlers={RoutingError: _routing_error})
        self.middleware = wrap_middleware(app, core, self.max_body_size)
        stack = ServerErrorMiddleware(self._dispatch, handler=_server_error)
        self.stack = configure(stack, app._export_settings())

    async def _dispatch(self, scope, receive, send):
        if scope["type"] == "http":
            deadline = scope["bessemer.deadline"]
            return await deadline.run(self.middleware, scope, receive, send)
        return await self.middleware(scope, receive, send)

    @asynccontextmanager
    async def session(self, *, startup=False):
        loop = asyncio.get_running_loop()
        if self.active is not None:
            if startup or self.active.owner._loop is not loop:
                raise RuntimeError(
                    "The app already has an ASGI lifespan on another task or loop"
                )
            async with self.active.session() as worker:
                yield worker
            return
        worker = Worker(
            self.app,
            event_loop="asyncio",
            _host_loop=loop,
            max_response_size=self.max_response_size,
        )
        try:
            async with worker._app_dependency_stack:
                if not startup:
                    await worker._prepare_app_dependencies()
                yield worker
        finally:
            if startup:
                await worker._shutdown_cpu()
            await asyncio.to_thread(worker._executor.shutdown)
            await asyncio.to_thread(worker._cleanup_executor.shutdown)

    @asynccontextmanager
    async def lifespan(self, app):
        async with self.session(startup=True) as worker:
            default = app._configure_cpu(1)
            for mounted in worker._cpu_apps[1:]:
                mounted._configure_cpu(1, default=default)
            state = None
            if app.lifespan is not None:
                state = await worker._app_dependency_stack.enter_async_context(
                    app.lifespan(app)
                )
            await worker._prepare_app_dependencies()
            self.active = _Bindings(worker)
            worker._app_dependency_stack.push_async_callback(self.active.close)
            try:
                yield state
            finally:
                self.active = None

    async def __call__(self, scope, receive, send):
        scope["app"] = self.app
        if self.app.root_path:
            scope["root_path"] = self.app.root_path
        if scope["type"] == "lifespan":
            if not self.startup.acquire(blocking=False):
                raise RuntimeError("The app already has an active ASGI lifespan")
            try:
                return await self.stack(scope, receive, send)
            finally:
                self.startup.release()
        if not self.capacity.acquire(blocking=False):
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1013})
            return await JSONResponse({"detail": "Service Unavailable"}, 503)(
                scope, receive, send
            )
        try:
            if scope["type"] == "http":
                scope["bessemer.deadline"] = _Deadline(self.request_timeout)
            await self.stack(scope, receive, send)
        finally:
            self.capacity.release()
