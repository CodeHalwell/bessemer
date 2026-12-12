"""Public helpers shared by FastAPI and Bessemer."""

import asyncio
import contextvars
import importlib.util
import sys
import threading
import unittest
from contextlib import contextmanager

from bessemer import App, BackgroundTasks, JSONResponse, Request, UploadFile
from bessemer.background import StarletteBackgroundTasks
from bessemer.concurrency import contextmanager_in_threadpool, run_until_first_complete
from bessemer.datastructures import (
    Default,
    DefaultPlaceholder,
    StarletteUploadFile,
    State,
)
from bessemer.exceptions import (
    EndpointContext,
    FastAPIDeprecationWarning,
    RequestValidationError,
    ResponseValidationError,
    ValidationException,
    WebSocketRequestValidationError,
)
from bessemer.testclient import TestClient


class HelperTests(unittest.TestCase):
    def test_state_shares_its_mapping_and_preserves_scope_storage(self):
        backing = {"first": 1}
        state = State(backing)
        self.assertEqual(state.first, 1)
        state.first = 2
        state["second"] = 3
        self.assertEqual(backing, {"first": 2, "second": 3})
        self.assertEqual(list(state), ["first", "second"])
        self.assertEqual(len(state), 2)
        del state["first"]
        del state.second
        self.assertFalse(backing)
        self.assertIsInstance(App().state, State)
        request = Request._bare("GET", "/")
        request.state["example"] = "value"
        self.assertEqual(vars(request.state), {"example": "value"})

    def test_default_and_import_aliases(self):
        self.assertEqual(Default(False), DefaultPlaceholder(False))
        self.assertFalse(Default(None))
        self.assertTrue(Default(1))
        self.assertIs(StarletteUploadFile, UploadFile)
        self.assertIs(StarletteBackgroundTasks, BackgroundTasks)
        tasks, events = StarletteBackgroundTasks(), []
        tasks.add_task(func=lambda: events.append("new"))
        tasks.add_task(function=lambda: events.append("old"))
        asyncio.run(tasks())
        self.assertEqual(events, ["new", "old"])

    def test_validation_context_and_legacy_details(self):
        details = [{"loc": ["body"], "msg": "required"}]
        context = EndpointContext(
            function="create", file="app.py", line=12, path="POST /items"
        )
        for error_type in (
            RequestValidationError,
            ResponseValidationError,
            WebSocketRequestValidationError,
        ):
            exception = error_type(errors=details, endpoint_ctx=context)
            self.assertIsInstance(exception, ValidationException)
            self.assertEqual(exception.errors(), details)
            self.assertEqual(exception.endpoint_path, "POST /items")
            self.assertEqual(exception.endpoint_file, "app.py")
            self.assertEqual(exception.endpoint_line, 12)
            self.assertEqual(exception.endpoint_function, "create")
            self.assertEqual(error_type(details=details).errors(), details)
            if importlib.util.find_spec("fastapi"):
                import fastapi.exceptions as reference

                self.assertEqual(
                    str(exception),
                    str(
                        getattr(reference, error_type.__name__)(
                            details, endpoint_ctx=context
                        )
                    ),
                )

    def test_response_model_errors_report_the_original_route_to_handlers(self):
        app = App(root_path="/prefix")
        seen = []

        @app.exception_handler(ResponseValidationError)
        async def handle(request, error):
            seen.append(error)
            return JSONResponse({"reported": True}, status_code=409)

        @app.get("/items/{item}", response_model=int)
        async def broken(item: int):
            return "invalid"

        with TestClient(app) as client:
            self.assertEqual(client.get("/items/14").status_code, 409)
        self.assertEqual(seen[0].endpoint_path, "GET /prefix/items/{item}")
        self.assertEqual(seen[0].endpoint_function, "broken")
        self.assertEqual(seen[0].endpoint_line, broken.__code__.co_firstlineno)
        self.assertEqual(seen[0].endpoint_file, broken.__code__.co_filename)

    @unittest.skipUnless(importlib.util.find_spec("pydantic"), "requires Pydantic")
    def test_optional_model_aliases(self):
        from bessemer.exceptions import RequestErrorModel, WebSocketErrorModel

        self.assertEqual(RequestErrorModel.__name__, "Request")
        self.assertEqual(WebSocketErrorModel.__name__, "WebSocket")

    @unittest.skipUnless(
        importlib.util.find_spec("pydantic") and sys.version_info < (3, 14),
        "requires Pydantic v1 compatibility",
    )
    def test_pydantic_v1_values_do_not_fall_back_to_instance_dictionaries(self):
        from bessemer.encoders import jsonable_encoder
        from bessemer.exceptions import PydanticV1NotSupportedError
        from pydantic.v1 import BaseModel

        class Legacy(BaseModel):
            name: str

        with self.assertRaises(PydanticV1NotSupportedError):
            jsonable_encoder(Legacy(name="obsolete"))


class ConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_exit_observes_the_same_context_and_can_suppress(self):
        marker = contextvars.ContextVar("marker")
        loop_thread = threading.get_ident()
        events = []

        @contextmanager
        def resource():
            self.assertNotEqual(threading.get_ident(), loop_thread)
            token = marker.set("enter")
            try:
                yield 42
            except ValueError:
                events.append(marker.get())
            finally:
                self.assertNotEqual(threading.get_ident(), loop_thread)
                marker.reset(token)

        async with contextmanager_in_threadpool(resource()) as value:
            self.assertEqual(value, 42)
            raise ValueError("handled")
        self.assertEqual(events, ["enter"])

    async def test_cancelled_entry_still_closes_an_acquired_resource(self):
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        release, closed = threading.Event(), threading.Event()

        @contextmanager
        def resource():
            loop.call_soon_threadsafe(ready.set)
            if not release.wait(5):
                raise TimeoutError("entry never released")
            try:
                yield
            finally:
                closed.set()

        async def run():
            async with contextmanager_in_threadpool(resource()):
                self.fail("cancelled entry ran the body")

        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(ready.wait(), 3)
            task.cancel()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())

    async def test_first_complete_cancels_and_awaits_others(self):
        events = []
        ready = asyncio.Event()

        async def winner(name):
            await ready.wait()
            events.append(name)

        async def waiter():
            ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                events.append("closed")

        with self.assertWarns(FastAPIDeprecationWarning):
            await run_until_first_complete((winner, {"name": "won"}), (waiter, {}))
        self.assertEqual(events, ["won", "closed"])
