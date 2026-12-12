"""Explicit OpenTelemetry providers. All requests run directly on the worker."""

import importlib.util
import unittest
from contextlib import contextmanager
from unittest.mock import Mock

from bessemer import App, BackgroundTasks, Depends, Request, WebSocket
from bessemer.exceptions import RequestValidationError
from bessemer.telemetry import TelemetryConfig, get_telemetry_data
from bessemer.worker import Worker
from envelopes import payload


class TelemetryOptionsTests(unittest.TestCase):
    def test_disabled_and_empty_configs_are_inert(self):
        self.assertIsNone(get_telemetry_data())
        self.assertIsNone(App(telemetry={})._telemetry)
        provider = Mock()
        app = App(telemetry=TelemetryConfig(tracing=False, tracer_provider=provider))
        self.assertIsNone(app._telemetry)
        provider.get_tracer.assert_not_called()

    def test_invalid_options_and_implicit_exporters_are_rejected(self):
        for options in ({"trace": True}, {"exclude": "x"}, {"logs": 1}, True):
            with self.subTest(options=options), self.assertRaises(TypeError):
                App(telemetry=options)
        with self.assertRaisesRegex(ValueError, "auto_configure"):
            App(telemetry={"auto_configure": True})


class _Provider:
    def __init__(self):
        self.spans = []
        self.config = TelemetryConfig(
            tracer_provider=self, meter_provider=self, logger_provider=self
        )
        self.meter = Mock()
        self.histogram = self.meter.create_histogram.return_value
        self.active = self.meter.create_up_down_counter.return_value
        self.logger = Mock()

    def get_tracer(self, name):
        return self

    def get_meter(self, name):
        return self.meter

    def get_logger(self, name):
        return self.logger

    @contextmanager
    def start_as_current_span(self, name, **kwargs):
        span = Mock()
        self.spans.append((name, kwargs, span))
        yield span


@unittest.skipUnless(importlib.util.find_spec("opentelemetry"), "optional OTel API")
class ProviderTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.provider = _Provider()

    def test_http_operations_and_context_lifetime(self):
        from opentelemetry import context

        app = App(telemetry=self.provider.config)
        captured = []
        completed = []

        def resource():
            return "sensitive"

        marker = Depends(resource)

        @app.get("/items/{item}")
        async def get(
            request: Request, item: int, tasks: BackgroundTasks, value=marker
        ):
            data = get_telemetry_data()
            captured.append(context.get_current())
            tasks.add_task(completed.append, item)
            return [
                data.request is request,
                data.values["item"],
                data.values["value"] == value,
            ]

        metadata = {
            "path": "/items/sensitive",
            "query_string": "key=sensitive",
            "headers": [("authorization", "sensitive")],
        }
        with Worker(app) as worker:
            result = worker.submit(0, {"item": 3, "__bessemer_request__": metadata})
            self.assertEqual(payload(result.result(3)), (200, [True, 3, True]))
        self.assertIsNone(get_telemetry_data(captured[0]))
        self.assertEqual(completed, [3])
        self.assertEqual(
            [name for name, _, _ in self.provider.spans],
            [
                "GET /items/{item}",
                "bessemer.dependency",
                "bessemer.endpoint",
                "bessemer.serialize_response",
                "bessemer.background_task",
            ],
        )
        active = self.provider.active.add.call_args_list
        self.assertEqual([change.args[0] for change in active], [1, -1])
        duration, attrs = self.provider.histogram.record.call_args.args
        self.assertGreaterEqual(duration, 0)
        self.assertEqual(attrs["http.response.status_code"], 200)
        self.assertEqual(attrs["http.route"], "/items/{item}")
        self.assertNotIn("sensitive", repr([attrs, self.provider.spans, active]))

    def test_only_native_trusted_trace_metadata_is_joined_through_middleware(self):
        from opentelemetry import trace

        trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
        parent = f"00-{trace_id}-00f067aa0ba902b7-01"
        app = App(telemetry=self.provider.config)
        seen = []
        contexts = []

        @app.middleware("http")
        async def audit(request, call_next):
            seen.append(request is get_telemetry_data().request)
            return await call_next(request)

        @app.get("/")
        def current(request: Request):
            span = trace.get_current_span().get_span_context()
            contexts.append((request.traceparent, format(span.trace_id, "032x")))
            return True

        args = {"__bessemer_request__": {"headers": [("traceparent", parent)]}}
        trusted = {**args, "__bessemer_trace__": {"traceparent": parent}}
        with Worker(app) as worker:
            for metadata in (args, trusted, args):
                self.assertEqual(worker.submit(0, metadata).result(3)[0], 200)
        self.assertEqual(
            contexts, [(None, "0" * 32), (parent, trace_id), (None, "0" * 32)]
        )
        self.assertEqual(seen, [True, True, True])
        self.assertEqual(sum(name == "GET /" for name, _, _ in self.provider.spans), 3)

    def test_exclusion_applies_before_operation_spans(self):
        config = dict(
            self.provider.config,
            exclude=lambda scope: scope["path"] == "/skip",
            operation_spans=False,
        )
        app = App(telemetry=config)

        @app.get("/skip")
        def excluded():
            return get_telemetry_data() is None

        @app.get("/keep")
        def included():
            return get_telemetry_data() is not None

        with Worker(app) as worker:
            for route in (0, 1):
                self.assertEqual(
                    payload(worker.submit(route, {}).result(3)), (200, True)
                )
        self.assertEqual([s[0] for s in self.provider.spans], ["GET /keep"])
        self.provider.histogram.record.assert_called_once()

    def test_validation_and_unhandled_errors_have_no_unsafe_data(self):
        app = App(telemetry=self.provider.config)

        @app.get("/invalid")
        async def invalid():
            raise RequestValidationError([{"input": "sensitive"}], body="sensitive")

        @app.get("/error")
        async def error():
            raise RuntimeError("sensitive")

        with Worker(app) as worker:
            self.assertEqual(worker.submit(0, {}).result(3)[0], 422)
            with self.assertLogs("bessemer", level="ERROR"):
                self.assertEqual(worker.submit(1, {}).result(3)[0], 500)
        logs = self.provider.logger.emit.call_args_list
        self.assertEqual(
            [log.kwargs["severity_text"] for log in logs], ["WARN", "ERROR"]
        )
        self.assertEqual(
            logs[0].kwargs["attributes"]["bessemer.validation.error_count"], 1
        )
        self.assertEqual(logs[1].kwargs["attributes"]["error.type"], "RuntimeError")
        attrs = self.provider.histogram.record.call_args.args[1]
        self.assertEqual(attrs["error.type"], "RuntimeError")
        self.assertNotIn("sensitive", repr([attrs, logs, self.provider.spans]))

    def test_websocket_context_and_errors_exclude_http_metrics(self):
        app = App(telemetry=self.provider.config)
        captured = []

        @app.websocket("/ws")
        async def session(socket: WebSocket):
            captured.append(get_telemetry_data().websocket is socket)
            raise ValueError("sensitive")

        channel = Mock()
        args = {
            "__bessemer_request__": {"path": "/ws"},
            "__bessemer_websocket__": channel,
        }
        with Worker(app) as worker, self.assertLogs("bessemer", level="ERROR"):
            worker.submit(0, args).result(3)
        self.assertEqual(captured, [True])
        self.assertEqual(self.provider.spans[0][0], "WS /ws")
        self.assertEqual(
            self.provider.logger.emit.call_args.kwargs["event_name"],
            "bessemer.websocket.exception",
        )
        channel.close.assert_called_once_with(1011, "")
        self.provider.active.add.assert_not_called()
        self.provider.histogram.record.assert_not_called()

    def test_websocket_background_tasks_are_traced(self):
        app = App(telemetry=self.provider.config)
        completed = []

        @app.websocket("/ws")
        async def session(socket: WebSocket, tasks: BackgroundTasks):
            tasks.add_task(completed.append, socket.path)

        args = {
            "__bessemer_request__": {"path": "/ws"},
            "__bessemer_websocket__": Mock(),
        }
        with Worker(app) as worker:
            self.assertEqual(worker.submit(0, args).result(3)[0], 200)
        self.assertEqual(completed, ["/ws"])
        self.assertIn("bessemer.background_task", [s[0] for s in self.provider.spans])

    def test_older_loggers_receive_sanitized_records(self):
        records = []

        def emit(record):
            records.append(record)

        self.provider.logger.emit = emit
        app = App(telemetry={"logger_provider": self.provider})

        @app.get("/invalid")
        async def invalid():
            raise RequestValidationError([{"input": "sensitive"}])

        with Worker(app) as worker:
            self.assertEqual(worker.submit(0, {}).result(3)[0], 422)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].severity_text, "WARN")
        self.assertEqual(records[0].body, "bessemer.validation.failed")
        self.assertNotIn("sensitive", repr(records[0].attributes))

    def test_provider_failure_does_not_change_response_or_application_error(self):
        self.provider.start_as_current_span = Mock(side_effect=RuntimeError)
        self.provider.active.add.side_effect = RuntimeError
        self.provider.histogram.record.side_effect = RuntimeError
        self.provider.logger.emit.side_effect = RuntimeError
        app = App(telemetry=self.provider.config)

        @app.get("/ok")
        async def ok():
            return "ok"

        @app.get("/invalid")
        async def invalid():
            raise RequestValidationError([])

        with Worker(app) as worker:
            self.assertEqual(payload(worker.submit(0, {}).result(3)), (200, "ok"))
            self.assertEqual(worker.submit(1, {}).result(3)[0], 422)
