"""Opt-in OpenTelemetry providers for Python HTTP and WebSocket endpoints."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from time import perf_counter, time_ns
from typing import Any, TypedDict

__all__ = ["TelemetryConfig", "TelemetryData", "get_telemetry_data"]


class TelemetryConfig(TypedDict, total=False):
    tracer_provider: Any
    meter_provider: Any
    logger_provider: Any
    tracing: bool
    metrics: bool
    logs: bool
    operation_spans: bool
    auto_configure: bool
    exclude: Callable[[dict[str, Any]], bool] | None


@dataclass(kw_only=True, repr=False)
class TelemetryData:
    """Local data for synchronous processors. Never sent as span attributes."""

    request: Any = None
    websocket: Any = None
    body: Any = None
    values: dict[str, Any] | None = None
    errors: Sequence[Any] | None = None


@dataclass
class _Observation:
    route: str
    data: TelemetryData | None
    status: int | None = None
    failure: str | None = None


_KEY = "bessemer.telemetry.request"


def _observation(context=None):
    if context is None:
        try:
            from opentelemetry.context import get_current
        except ImportError:
            return None
        context = get_current()
    observation = context.get(_KEY)
    return observation if isinstance(observation, _Observation) else None


def get_telemetry_data(context=None) -> TelemetryData | None:
    """Retrieve the local data of an active instrumented request or session."""
    observation = _observation(context)
    return observation.data if observation is not None else None


def _checked(config):
    if not isinstance(config, Mapping):
        raise TypeError("telemetry must be a mapping")
    unknown = set(config) - TelemetryConfig.__annotations__.keys()
    if unknown:
        raise TypeError(f"unknown telemetry option: {unknown.pop()}")
    for key in ("tracing", "metrics", "logs", "operation_spans", "auto_configure"):
        if key in config and type(config[key]) is not bool:
            raise TypeError(f"telemetry {key} must be a boolean")
    if config.get("auto_configure"):
        raise ValueError(
            "telemetry auto_configure is unsupported; supply providers explicitly"
        )
    if config.get("exclude") is not None and not callable(config["exclude"]):
        raise TypeError("telemetry exclude must be callable")
    return {
        name: config.get(name + "_provider")
        for name, switch in (
            ("tracer", "tracing"),
            ("meter", "metrics"),
            ("logger", "logs"),
        )
        if config.get(switch, True) and config.get(name + "_provider") is not None
    }


def configure(config):
    providers = _checked(config)
    if not providers:
        return None
    try:
        from opentelemetry import context, trace
    except ImportError as error:
        raise ImportError("telemetry providers require bessemer[otel]") from error
    instruments = {}
    for name, provider in providers.items():
        get = getattr(provider, "get_" + name, None)
        if not callable(get):
            raise TypeError(f"telemetry {name}_provider needs get_{name}()")
        instruments[name] = get("bessemer")
    return _Telemetry(config, instruments, context, trace)


def _logger_emit(logger):
    # The original OTel logs API accepted a LogRecord positional argument.
    from inspect import signature

    try:
        from opentelemetry import logs
    except ImportError:
        from opentelemetry import _logs as logs

    emit = logger.emit
    legacy = tuple(signature(emit).parameters) == ("record",)

    def log(event, level, attrs):
        fields = {
            "timestamp": time_ns(),
            "severity_text": level,
            "severity_number": logs.SeverityNumber[level],
            "body": event,
            "attributes": attrs,
        }
        if legacy:
            emit(logs.LogRecord(**fields))
        else:
            emit(event_name=event, **fields)

    return log


class _Telemetry:
    def __init__(self, config, instruments, context, trace):
        self.context = context
        self.trace = trace
        self.tracer = instruments.get("tracer")
        self.log = (
            _logger_emit(instruments["logger"]) if "logger" in instruments else None
        )
        self.exclude = config.get("exclude")
        self.operations = self.tracer is not None and config.get(
            "operation_spans", True
        )
        self.duration = self.active = None
        if (meter := instruments.get("meter")) is not None:
            self.duration = meter.create_histogram(
                "http.server.request.duration", unit="s"
            )
            self.active = meter.create_up_down_counter(
                "http.server.active_requests", unit="{request}"
            )

    @contextmanager
    def _span(self, name, **kwargs):
        # Do not let a broken provider affect application behaviour or receive
        # exceptions containing request data through the context manager.
        stack = ExitStack()
        span = None
        if self.tracer is not None:
            with suppress(Exception):
                span = stack.enter_context(
                    self.tracer.start_as_current_span(
                        name,
                        record_exception=False,
                        set_status_on_exception=False,
                        **kwargs,
                    )
                )
        try:
            yield span
        finally:
            with suppress(Exception):
                stack.close()

    @contextmanager
    def observe(self, connection, path, *, websocket=False):
        if self.exclude is not None and self.exclude(connection.scope):
            token = self.context.attach(self.context.set_value(_KEY, None))
            try:
                yield None
            finally:
                self.context.detach(token)
            return
        data = (
            TelemetryData(websocket=connection)
            if websocket
            else TelemetryData(request=connection)
        )
        observation = _Observation(path, data)
        token = self.context.attach(self.context.set_value(_KEY, observation))
        try:
            with self._server(connection, observation, websocket):
                yield observation
        finally:
            observation.data = None
            self.context.detach(token)

    @contextmanager
    def _server(self, connection, observation, websocket):
        method = "WS" if websocket else connection.method
        attributes = {"url.scheme": connection.scope["scheme"]}
        if websocket:
            attributes["network.protocol.name"] = "websocket"
        else:
            attributes["http.request.method"] = method
        meter = not websocket and self.active is not None
        started = perf_counter()
        if meter:
            with suppress(Exception):
                self.active.add(1, attributes)
        try:
            with self._span(
                f"{method} {observation.route}",
                kind=self.trace.SpanKind.SERVER,
                attributes={**attributes, "http.route": observation.route},
            ) as span:
                try:
                    yield
                except BaseException as error:
                    observation.failure = type(error).__name__
                    raise
                finally:
                    self._finish(observation, span, attributes, started, meter)
        finally:
            if meter:
                with suppress(Exception):
                    self.active.add(-1, attributes)

    def _finish(self, observation, span, attrs, started, meter):
        attributes = {**attrs, "http.route": observation.route}
        if observation.status is not None:
            attributes["http.response.status_code"] = observation.status
            if observation.status >= 500 and not observation.failure:
                observation.failure = str(observation.status)
        if observation.failure:
            attributes["error.type"] = observation.failure
        if span is not None:
            with suppress(Exception):
                span.set_attributes(attributes)
                if observation.failure:
                    span.set_status(self.trace.StatusCode.ERROR)
        if meter:
            with suppress(Exception):
                self.duration.record(max(0, perf_counter() - started), attributes)

    def error(self, error, *, validation=False):
        observation = _observation()
        if observation is None or observation.data is None:
            return
        attrs = {"http.route": observation.route}
        if validation:
            observation.data.errors = error.errors()
            observation.data.body = error.body
            attrs["bessemer.validation.error_count"] = len(observation.data.errors)
            event, level = "bessemer.validation.failed", "WARN"
        else:
            observation.failure = attrs["error.type"] = type(error).__name__
            event = (
                "bessemer.websocket.exception"
                if observation.data.websocket is not None
                else "http.server.request.exception"
            )
            level = "ERROR"
        if self.log is not None:
            with suppress(Exception):
                self.log(event, level, attrs)

    def operation(self, name):
        if not self.operations or _observation() is None:
            return nullcontext()
        return self._span(f"bessemer.{name}")

    def wrap_plan(self, execute):
        async def call(plan, arguments, stack, future):
            endpoint = getattr(plan, "id", -1) == -1
            if endpoint and (data := get_telemetry_data()) is not None:
                data.values = arguments
            with self.operation("endpoint" if endpoint else "dependency"):
                return await execute(plan, arguments, stack, future)

        return call

    def wrap_response(self, serialize):
        def response(route, result):
            with self.operation("serialize_response"):
                return serialize(route, result)

        return response

    def wrap_tasks(self, run):
        async def background(tasks, future):
            for task in tasks:
                with self.operation("background_task"):
                    await run((task,), future)

        return background
