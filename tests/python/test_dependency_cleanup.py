"""Regression checks for dependency teardown. Run against an installed Bessemer wheel."""

import asyncio
import contextvars
import http.client
import queue
import sys
import threading
import unittest
from contextlib import AsyncExitStack, ExitStack, closing
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bessemer import (
    App,
    BackgroundTasks,
    Depends,
    HTTPException,
    PlainTextResponse,
    StreamingResponse,
)
from bessemer.testclient import TestClient
from bessemer.worker import Worker, _AfterResponse

LOOPS = ("asyncio", "bessemer") if sys.platform in ("linux", "darwin") else ("asyncio",)


class DependencyCleanupTests(unittest.TestCase):
    def test_sync_exit_can_release_a_resource_while_another_request_waits(self):
        for loop, lanes, workers, cancel in product(
            LOOPS, (1, 2), (1, 3), (False, True)
        ):
            with self.subTest(loop=loop, lanes=lanes, workers=workers, cancel=cancel):
                self._saturate_pool(loop, lanes, workers, cancel)

    def _saturate_pool(self, loop, lanes, workers, cancel):
        app = App()
        resource = threading.BoundedSemaphore(1)
        ready, waiting = queue.Queue(), queue.Queue()
        exiting, release = threading.Event(), threading.Event()
        outcomes = []
        handler_threads = set()
        lock = threading.Lock()

        def borrow(holder: bool):
            if not holder:
                waiting.put(threading.get_ident())
            # Time limits only bound failures. The test advances each phase
            # after the preceding one has been observed on the server.
            if not resource.acquire(timeout=10):
                raise HTTPException(503, "Resource acquisition timed out")
            try:
                yield holder
            except asyncio.CancelledError:
                outcomes.append("cancelled")
                raise
            else:
                outcomes.append("completed")
            finally:
                try:
                    if holder:
                        exiting.set()
                        if not release.wait(8):
                            raise RuntimeError("cleanup was never released")
                finally:
                    resource.release()

        dep = Depends(borrow)

        @app.get("/")
        async def endpoint(holding=dep):
            with lock:
                handler_threads.add(threading.get_ident())
            if holding:
                gate = asyncio.Event()
                ready.put((asyncio.get_running_loop(), gate))
                async with asyncio.timeout(15):
                    await gate.wait()
            return {"ok": True}

        @app.get("/probe")
        async def probe():
            return "admitted"

        options = {
            "event_loop": loop,
            "loops": lanes,
            "sync_workers": workers,
            "max_in_flight": workers + 1,
            "request_timeout": 20,
        }
        with (
            TestClient(app, timeout=5, server_options=options) as client,
            ExitStack() as stack,
        ):
            # TestClient serializes its requests. Use independent connections
            # so every waiting request can occupy one handler thread.
            def start(holder):
                conn = http.client.HTTPConnection("127.0.0.1", client._port, timeout=10)
                stack.enter_context(closing(conn))
                conn.request("GET", f"/?holder={holder}")
                return conn

            try:
                first = start(True)
                owner, gate = ready.get(timeout=5)
                others = [start(False) for _ in range(workers)]
                blocked = {waiting.get(timeout=5) for _ in others}
                self.assertEqual(len(blocked), workers)
                if cancel:
                    first.close()
                else:
                    owner.call_soon_threadsafe(gate.set)
                self.assertTrue(exiting.wait(5), "cleanup queued behind acquisitions")
                self.assertEqual(outcomes, ["cancelled" if cancel else "completed"])
                # Even after disconnect the admission slot stays with cleanup.
                self.assertEqual(client.get("/probe").status_code, 503)
            finally:
                release.set()
            for conn in others if cancel else [first, *others]:
                with conn.getresponse() as response:
                    response.read()
                    self.assertEqual(response.status, 200)
            self.assertEqual(outcomes[1:], ["completed"] * workers)
            self.assertEqual(len(handler_threads), lanes)

    def test_http_middleware_child_task_keeps_the_context_for_cleanup(self):
        app = App()
        marker = contextvars.ContextVar("marker")
        cleaned = threading.Event()
        events = []

        async def dependency():
            token = marker.set("active")
            try:
                yield marker.get()
            finally:
                marker.reset(token)
                events.append("reset")
                cleaned.set()

        @app.middleware("http")
        async def middleware(request, call_next):
            return await asyncio.create_task(call_next(request))

        dep = Depends(dependency)

        @app.get("/")
        async def endpoint(
            tasks: BackgroundTasks, stream: bool, defer: bool, value=dep
        ):
            if defer:

                async def check_context():
                    events.append(marker.get())

                tasks.add_task(check_context)
            if stream:

                async def chunks():
                    yield marker.get().encode()

                return StreamingResponse(chunks())
            return {"value": value}

        for loop, lanes in product(LOOPS, (1, 2)):
            options = {"event_loop": loop, "loops": lanes}
            with TestClient(app, timeout=5, server_options=options) as client:
                for stream, defer in product((False, True), repeat=2):
                    with self.subTest(
                        loop=loop, lanes=lanes, stream=stream, defer=defer
                    ):
                        events.clear()
                        cleaned.clear()
                        response = client.get(
                            "/", params={"stream": stream, "defer": defer}
                        )
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(
                            response.text if stream else response.json()["value"],
                            "active",
                        )
                        self.assertTrue(cleaned.wait(2))
                        self.assertEqual(
                            events, ["active", "reset"] if defer else ["reset"]
                        )

    def test_falsey_handler_error_is_delivered_to_the_dependency(self):
        for loop, lanes, middleware in product(LOOPS, (1, 2), (False, True)):
            with self.subTest(loop=loop, lanes=lanes, middleware=middleware):
                self._check_error_cleanup(loop, lanes, middleware)

    def _check_error_cleanup(self, loop, lanes, middleware):
        app = App()
        events = []

        class Failure(HTTPException):
            def __bool__(self):
                return False

        class NoTruthValue(Failure):
            def __bool__(self):
                events.append("truth test")
                raise AssertionError("exceptions must never be truth tested")

        if middleware:
            # Exercise the shielded exit task as well as inline cleanup.
            @app.middleware("http")
            async def wrap(request, call_next):
                return await call_next(request)

        def sync_transaction():
            try:
                yield
            except Failure as error:
                events.append(("sync", type(error)))
                raise
            else:
                events.append("commit")

        async def async_transaction():
            try:
                yield
            except Failure as error:
                events.append(("async", type(error)))
                raise
            else:
                events.append("commit")

        dependencies = [Depends(sync_transaction), Depends(async_transaction)]

        @app.get("/sync", dependencies=dependencies)
        def sync_handler(explode: bool):
            raise (NoTruthValue if explode else Failure)(409, "Conflict")

        @app.get("/async", dependencies=dependencies)
        async def async_handler(explode: bool):
            raise (NoTruthValue if explode else Failure)(409, "Conflict")

        options = {"event_loop": loop, "loops": lanes}
        with TestClient(app, timeout=5, server_options=options) as client:
            for path, explode in product(("/sync", "/async"), (False, True)):
                with self.subTest(path=path, explode=explode):
                    events.clear()
                    expected = NoTruthValue if explode else Failure
                    response = client.get(path, params={"explode": explode})
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(events, [("async", expected), ("sync", expected)])

    def test_replacing_a_stream_gives_consistent_dependency_outcomes(self):
        def outcome(loop, lanes, add_task):
            app = App()
            outcomes = []
            events = []
            done = threading.Event()

            async def resource():
                try:
                    yield
                except BaseException as error:
                    outcomes.append(type(error).__name__)
                    raise
                else:
                    outcomes.append("clean exit")
                finally:
                    done.set()

            @app.middleware("http")
            async def replace(request, call_next):
                await call_next(request)
                return PlainTextResponse("replacement")

            dependency = Depends(resource)

            @app.get("/")
            async def route(tasks: BackgroundTasks, unused=dependency):
                if add_task:
                    tasks.add_task(events.append, "task ran")

                async def chunks():
                    events.append("original stream iterated")
                    yield b"original"

                return StreamingResponse(chunks())

            options = {"event_loop": loop, "loops": lanes}
            with TestClient(app, timeout=5, server_options=options) as client:
                self.assertEqual(client.get("/").text, "replacement")
                self.assertTrue(done.wait(2))

            # test_exception_boundaries.py requires tasks to run after a
            # successful replacement. Both requests have the same outcome.
            self.assertEqual(events, ["task ran"] if add_task else [])
            self.assertEqual(len(outcomes), 1)
            return outcomes[0]

        for loop, lanes, add_task in product(LOOPS, (1, 2), (False, True)):
            with self.subTest(loop=loop, lanes=lanes, add_task=add_task):
                self.assertEqual(outcome(loop, lanes, add_task), "clean exit")


class PostResponseCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def _shutdown_during_cleanup(self, failure=None):
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def cleanup():
            entered.set()
            await release.wait()
            finished.set()
            if failure is not None:
                raise failure

        stack = AsyncExitStack()
        stack.push_async_callback(cleanup)
        worker = SimpleNamespace(
            _after_responses=set(),
            _finish_exit=Worker._finish_exit,
            _run_tasks=AsyncMock(),
        )
        handle = _AfterResponse(worker, None, (), stack, contextvars.copy_context())
        task = handle.start(True)
        async with asyncio.timeout(2):
            await entered.wait()
            # close() cancels its task before yielding to this callback.
            asyncio.get_running_loop().call_soon(release.set)
            await handle.close()
        self.assertTrue(task.cancelling())
        self.assertTrue(finished.is_set())
        self.assertFalse(worker._after_responses)

    async def test_shutdown_waits_for_cleanup_without_logging_cancellation(self):
        with self.assertNoLogs("bessemer", "ERROR"):
            await self._shutdown_during_cleanup()

    async def test_shutdown_still_logs_exceptions_raised_by_cleanup(self):
        for failure in (RuntimeError(), asyncio.CancelledError()):
            with (
                self.subTest(error=type(failure)),
                self.assertLogs("bessemer", "ERROR") as logs,
            ):
                await self._shutdown_during_cleanup(failure)
                self.assertIn(
                    f"Unhandled {type(failure).__name__} in post-response cleanup",
                    logs.output[0],
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
