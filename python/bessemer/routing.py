"""Route descriptions and router names matching ``fastapi.routing``."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from .application import Router

#: FastAPI's name for a router; Bessemer's ``Router`` has the same options.
APIRouter = Router


@dataclass(frozen=True)
class APIRoute:
    """A read-only description of an HTTP route, like FastAPI's ``APIRoute``.

    ``generate_unique_id_function`` receives one of these, and ``app.routes``
    lists them. Routes compile once at startup, so these are not editable:
    set ``operation_id=`` or ``generate_unique_id_function=`` instead.
    """

    path: str
    endpoint: Callable[..., Any]
    methods: frozenset[str] = frozenset({"GET"})
    name: str | None = None
    tags: tuple[str, ...] = ()
    summary: str | None = None
    description: str | None = None
    operation_id: str | None = None
    status_code: int | None = None
    response_model: Any = inspect.Parameter.empty
    response_class: Any = None
    responses: Mapping[Any, Any] = field(default_factory=dict)
    deprecated: bool = False
    include_in_schema: bool = True
    dependencies: tuple[Any, ...] = ()
    callbacks: tuple[APIRoute, ...] = ()
    max_body_size: int | None = None
    form_limits: Mapping[str, int] | None = None
    strict_content_type: bool | None = None
    response_description: str = "Successful Response"
    openapi_extra: dict | None = None
    generate_unique_id_function: Callable | None = None
    response_model_include: set | dict | None = None
    response_model_exclude: set | dict | None = None
    response_model_by_alias: bool = True
    response_model_exclude_unset: bool = False
    response_model_exclude_defaults: bool = False
    response_model_exclude_none: bool = False
    dependency_overrides_provider: Any = None
    _route: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if self._route is not None:
            return
        router = Router(
            strict_content_type=self.strict_content_type,
            route_class=type(self),
            dependency_overrides_provider=self.dependency_overrides_provider,
        )
        options = {
            k: v
            for k, v in vars(self).items()
            if k
            not in {
                "path",
                "endpoint",
                "_route",
                "dependency_overrides_provider",
                "strict_content_type",
            }
        }
        router.add_api_route(self.path, self.endpoint, **options)
        first = router._routes[0]
        object.__setattr__(self, "_route", first)
        object.__setattr__(self, "name", first.name)
        object.__setattr__(
            self, "methods", frozenset(route.method for route in router._routes)
        )

    def get_route_handler(self):
        async def dispatch(request):
            return await request._route_dispatch(request)

        return dispatch

    @property
    def path_format(self) -> str:
        from .application import _path_format

        return _path_format(self.path)

    @classmethod
    def _of(cls, route: Any) -> APIRoute:
        from .responses import JSONResponse

        model = route.response_model
        return cls(
            path=route.path,
            endpoint=route.handler,
            methods=frozenset({route.method}),
            name=route.name,
            tags=route.tags,
            summary=route.summary,
            description=route.description,
            operation_id=route.operation_id,
            status_code=route.status_code,
            response_model=None if model is _missing() else model,
            response_class=route.response_class or JSONResponse,
            responses=dict(route.responses or {}),
            deprecated=route.deprecated,
            include_in_schema=route.include_in_schema,
            dependencies=route.dependencies,
            callbacks=route.callbacks,
            max_body_size=route.max_body_size,
            form_limits=dict(route.form_limits or {}),
            strict_content_type=route.strict_content_type,
            response_description=route.response_description,
            openapi_extra=route.openapi_extra,
            generate_unique_id_function=route.generate_unique_id_function,
            dependency_overrides_provider=route.overrides_provider,
            _route=route,
            **{
                f"response_model_{k}": v
                for k, v in (route.response_model_options or {}).items()
            },
        )


@dataclass(frozen=True)
class APIWebSocketRoute:
    """A read-only description of a WebSocket route."""

    path: str
    endpoint: Callable[..., Any]
    name: str | None = None
    dependencies: tuple[Any, ...] = ()
    dependency_overrides_provider: Any = None

    @property
    def path_format(self) -> str:
        from .application import _path_format

        return _path_format(self.path)

    @classmethod
    def _of(cls, route: Any) -> APIWebSocketRoute:
        return cls(
            route.path,
            route.handler,
            route.name,
            route.dependencies,
            route.overrides_provider,
        )


def _missing() -> Any:
    import inspect

    return inspect.Parameter.empty


__all__ = ["APIRoute", "APIRouter", "APIWebSocketRoute"]


def checked_route_class(value, default):
    if value is None:
        return default
    if not isinstance(value, type) or not issubclass(value, APIRoute):
        raise TypeError("route_class must be an APIRoute subclass")
    return value


def route_middleware(route):
    cls = route.route_class
    if cls is None or cls.get_route_handler is APIRoute.get_route_handler:
        return route.middleware
    handler = cls._of(route).get_route_handler()
    if not callable(handler):
        raise TypeError("get_route_handler() must return a callable")

    async def wrapped(request, call_next):
        request._route_dispatch = call_next
        try:
            return await handler(request)
        finally:
            del request._route_dispatch

    return (*route.middleware, wrapped)


def request_handler(endpoint):
    """Adapt Starlette's one-argument request function to a compiled route."""
    from .request import Request

    if inspect.iscoroutinefunction(endpoint):

        async def call(request):
            return await endpoint(request)
    else:

        def call(request):
            return endpoint(request)

    call.__name__ = getattr(endpoint, "__name__", type(endpoint).__name__)
    call.__annotations__ = {"request": Request}
    call._bessemer_request_endpoint = True
    return call


def register_routes(router, routes):
    from .application import _path

    for route in routes:
        if isinstance(route, APIRoute):
            path = _path(router.prefix + _path(route.path))
            for method in sorted(route.methods):
                router._routes.append(replace(route._route, path=path, method=method))
        elif isinstance(route, APIWebSocketRoute):
            router.add_api_websocket_route(
                route.path,
                route.endpoint,
                name=route.name,
                dependencies=route.dependencies,
            )
            if route.dependency_overrides_provider is not None:
                router._routes[-1] = replace(
                    router._routes[-1],
                    overrides_provider=route.dependency_overrides_provider,
                )
        else:
            register_asgi_route(router, route)


def register_asgi_route(router, route):
    from ._asgi import mount_endpoint

    try:
        from starlette.routing import Route
    except ImportError:
        Route = ()
    if not isinstance(route, Route):
        raise TypeError(
            "routes must contain APIRoute, APIWebSocketRoute or Starlette Route entries"
        )
    endpoint = mount_endpoint(route, router.prefix)
    endpoint._bessemer_request_endpoint = True
    router.add_api_route(
        route.path,
        endpoint,
        methods=sorted(route.methods or {"GET"}),
        name=route.name,
        include_in_schema=False,
    )
