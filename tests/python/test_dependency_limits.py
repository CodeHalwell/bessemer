"""Concurrency, lifetime and cancellation of FastAPI dependency declarations."""

# ruff: noqa: B008 -- Dependency markers are defaults.
import asyncio
import concurrent.futures
import dataclasses
import importlib.util
import queue
import threading
import unittest
from typing import Annotated

from bessemer import (
    App,
    BackgroundTasks,
    Depends,
    HTTPException,
    Security,
    StreamingResponse,
)
from bessemer.testclient import TestClient
from bessemer.worker import Worker
from envelopes import payload


class DependencyLimitTests(unittest.TestCase):
    def test_limits_must_be_positive_integers(self):
        for marker in (Depends, Security):
            for invalid in (0, -1, True, 1.5, "1"):
                with (
                    self.subTest(marker=marker, invalid=invalid),
                    self.assertRaisesRegex(ValueError, "max_concurrency"),
                ):
                    marker(max_concurrency=invalid)
        with self.assertRaisesRegex(ValueError, "application-scoped"):
            Depends(scope="app", max_concurrency=1)

    def test_independent_declarations_survive_annotated_caching(self):
        def dependency():
            return "ok"

        first = Depends(dependency, max_concurrency=1)
        second = Depends(dependency, max_concurrency=1)
        self.assertIsNot(Annotated[str, first], Annotated[str, second])
        self.assertEqual(first, dataclasses.replace(first))
        self.assertNotEqual(first, dataclasses.replace(first, max_concurrency=2))

    def test_cache_hits_do_not_reacquire_capacity(self):
        calls = []

        async def resource():
            calls.append("open")
            yield len(calls)
            calls.append("closed")

        marker = Depends(resource, max_concurrency=1)
        app = App(dependencies=[marker])

        @app.get("/")
        async def index(a=marker, b=Depends(resource, max_concurrency=1)):
            return [a, b]

        with Worker(app) as worker:
            self.assertEqual(payload(worker.submit(0, {}).result(3)), (200, [1, 1]))
        self.assertEqual(calls, ["open", "closed"])

    def test_waiters_cancel_without_consuming_slots_or_blocking_other_routes(self):
        app = App()
        calls = []
        waiting = threading.Event()
        ready = queue.Queue()

        async def signal():
            waiting.set()

        async def original():
            raise AssertionError("override must apply")

        async def replacement():
            calls.append(1)
            if len(calls) == 1:
                event = asyncio.Event()
                ready.put((asyncio.get_running_loop(), event))
                await event.wait()
            return len(calls)

        app.dependency_overrides[original] = replacement
        shared = Security(original, max_concurrency=1)

        @app.get("/holder")
        async def holder(value=shared):
            return value

        @app.get("/waiter", dependencies=[Depends(signal), shared])
        async def waiter():
            return True

        @app.get("/independent")
        async def independent(value=Security(original, max_concurrency=1)):
            return value

        with Worker(app) as worker:
            first = worker.submit(0, {})
            loop, event = ready.get(timeout=3)
            try:
                second = worker.submit(1, {})
                self.assertTrue(waiting.wait(3))
                self.assertEqual(payload(worker.submit(2, {}).result(3)), (200, 2))
                self.assertFalse(second.done())
                second.cancel()
                with self.assertRaises(concurrent.futures.CancelledError):
                    second.result(3)
            finally:
                loop.call_soon_threadsafe(event.set)
            first.result(3)
            self.assertEqual(payload(worker.submit(0, {}).result(3)), (200, 3))

    def test_generator_holds_slot_until_cleanup_finishes(self):
        for synchronous in (False, True):
            with self.subTest(synchronous=synchronous):
                self._exercise_generator(synchronous)

    def _exercise_generator(self, synchronous):
        app = App()
        acquired, waiting = [], threading.Event()
        cleaning, release = threading.Event(), threading.Event()

        async def observe():
            if acquired:
                waiting.set()

        def sync_resource():
            acquired.append(1)
            yield len(acquired)
            cleaning.set()
            if not release.wait(5):
                raise RuntimeError("cleanup gate timed out")

        async def async_resource():
            acquired.append(1)
            yield len(acquired)
            cleaning.set()
            async with asyncio.timeout(5):
                while not release.is_set():
                    await asyncio.sleep(0.001)

        resource = sync_resource if synchronous else async_resource

        @app.get("/", dependencies=[Depends(observe)])
        async def index(value=Depends(resource, max_concurrency=1)):
            return value

        @app.get("/probe")
        def probe():
            return len(acquired)

        with Worker(app, sync_workers=1) as worker:
            first = worker.submit(0, {})
            try:
                self.assertTrue(cleaning.wait(3))
                second = worker.submit(0, {})
                self.assertTrue(waiting.wait(3))
                self.assertEqual(payload(worker.submit(1, {}).result(3)), (200, 1))
                self.assertFalse(second.done())
            finally:
                release.set()
            self.assertEqual(payload(first.result(3)), (200, 1))
            self.assertEqual(payload(second.result(3)), (200, 2))

    def test_failure_releases_generator_slot(self):
        attempts = []

        async def resource():
            attempts.append(1)
            if len(attempts) == 1:
                raise HTTPException(409)
            yield "ok"

        app = App()

        @app.get("/")
        async def index(value=Depends(resource, max_concurrency=1)):
            return value

        with Worker(app) as worker:
            self.assertEqual(worker.submit(0, {}).result(3)[0], 409)
            self.assertEqual(payload(worker.submit(0, {}).result(3)), (200, "ok"))

    def test_sync_waiter_times_out_then_a_fresh_request_acquires_the_slot(self):
        import http.client
        from contextlib import closing

        app = App()
        entered, release = threading.Event(), threading.Event()
        calls = []

        def dependency():
            calls.append(1)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("holder was never released")
            return len(calls)

        shared = Depends(dependency, max_concurrency=1)

        @app.get("/holder")
        @app.get("/waiter", timeout=0.1)
        async def endpoint(value=shared):
            return value

        with TestClient(app, server_options={"loops": 1, "sync_workers": 2}) as client:
            with closing(
                http.client.HTTPConnection("127.0.0.1", client._port, timeout=3)
            ) as conn:
                conn.request("GET", "/holder")
                try:
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(client.get("/waiter").status_code, 504)
                    self.assertEqual(len(calls), 1)
                finally:
                    release.set()
                self.assertEqual(conn.getresponse().read(), b"1")
            self.assertEqual(client.get("/holder").json(), 2)

    def test_limited_declarations_are_independent_per_event_loop(self):
        app = App()
        entered = queue.Queue()
        release = threading.Event()

        async def resource():
            entered.put(threading.get_ident())
            async with asyncio.timeout(5):
                while not release.is_set():
                    await asyncio.sleep(0.001)
            return "ok"

        @app.get("/")
        async def index(value=Depends(resource, max_concurrency=1)):
            return value

        with Worker(app) as worker, Worker(app) as other:
            requests = [worker.submit(0, {}), other.submit(0, {})]
            try:
                self.assertNotEqual(entered.get(timeout=3), entered.get(timeout=3))
            finally:
                release.set()
            self.assertEqual([f.result(3)[0] for f in requests], [200, 200])


class DependencyScopeTests(unittest.TestCase):
    def test_request_generator_cannot_depend_on_shorter_lived_resources(self):
        from bessemer.exceptions import DependencyScopeError

        async def inner():
            yield

        async def outer(value=Depends(inner, scope="function")):
            yield value

        app = App()

        @app.get("/")
        async def index(value=Depends(outer)):
            return value

        with self.assertRaises(DependencyScopeError):
            app.build()

    def test_function_and_request_cleanup_surround_stream_and_background(self):
        app = App()
        events = []
        closed = threading.Event()

        async def request_resource():
            yield
            events.append("request")
            closed.set()

        def function_resource(value=Depends(request_resource, scope="request")):
            yield
            events.append("function")

        @app.get("/")
        async def index(
            tasks: BackgroundTasks,
            value=Depends(function_resource, scope="function", max_concurrency=1),
        ):
            async def chunks():
                events.append("stream")
                yield b"ok"

            tasks.add_task(events.append, "background")
            return StreamingResponse(chunks())

        with TestClient(app) as client:
            self.assertEqual(client.get("/").text, "ok")
            self.assertTrue(closed.wait(3))
        self.assertEqual(events, ["function", "stream", "background", "request"])

    def test_explicit_request_exit_follows_buffered_delivery_without_tasks(self):
        app = App()
        release = threading.Event()
        closed = threading.Event()

        def resource():
            yield "ok"
            if release.wait(5):
                closed.set()

        @app.get("/")
        async def index(value=Depends(resource, scope="request")):
            return value

        with TestClient(app, timeout=3) as client:
            try:
                self.assertEqual(client.get("/").json(), "ok")
            finally:
                release.set()
            self.assertTrue(closed.wait(3))

    def test_failure_unwinds_functions_before_request_resources(self):
        app = App()
        events = []

        async def function():
            try:
                yield
            except HTTPException:
                events.append("function")
                raise

        async def request():
            try:
                yield
            except HTTPException:
                events.append("request")
                raise

        @app.get("/")
        async def index(
            a=Depends(function, scope="function"), b=Depends(request, scope="request")
        ):
            raise HTTPException(409)

        with Worker(app) as worker:
            self.assertEqual(worker.submit(0, {}).result(3)[0], 409)
        self.assertEqual(events, ["function", "request"])

    @unittest.skipUnless(importlib.util.find_spec("fastapi"), "requires FastAPI")
    def test_marker_validation_matches_fastapi(self):
        import fastapi

        for marker in (Depends, fastapi.Depends):
            for value in (1, 3, None):
                self.assertEqual(marker(max_concurrency=value).max_concurrency, value)
            for value in (False, 0, -3, "1"):
                with self.assertRaises(ValueError):
                    marker(max_concurrency=value)
