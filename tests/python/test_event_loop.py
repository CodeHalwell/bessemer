"""Behaviour tests for bessemer._loop.Loop (run against the installed wheel)."""

from __future__ import annotations

import asyncio
import contextvars
import errno
import gc
import http.client
import json
import logging
import os
import re
import select
import signal
import socket
import sys
import threading
import time
import unittest
import warnings
import weakref
from contextlib import asynccontextmanager
from email.utils import parsedate_to_datetime
from typing import ClassVar

import event_loop_env
from bessemer import App, BackgroundTasks, Request, WebSocket
from bessemer.responses import StreamingResponse
from bessemer.testclient import TestClient
from bessemer.worker import Worker

try:
    from bessemer import _loop as bessemer_loop
except ImportError as error:  # No native extension, or not Linux.
    raise unittest.SkipTest(f"the Rust event loop is unavailable: {error}") from error


def _open_descriptors() -> int:
    """How many descriptors this process has open (Linux and macOS)."""
    directory = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    return len(os.listdir(directory))


class LoopTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.loop = bessemer_loop.new_event_loop()
        self.addCleanup(self.loop.close)

    def run_soon(self, coro):
        return self.loop.run_until_complete(coro)


class SchedulingTests(LoopTestCase):
    def test_is_an_asyncio_loop(self) -> None:
        self.assertIsInstance(self.loop, asyncio.AbstractEventLoop)
        self.assertIsInstance(self.loop, asyncio.BaseEventLoop)

    def test_is_running_only_while_it_runs(self) -> None:
        seen = []

        async def probe():
            seen.append(self.loop.is_running())
            # An eager task starts at once only on a running loop.
            task = asyncio.Task(
                asyncio.sleep(0, "ran"), loop=self.loop, eager_start=True
            )
            seen.append(task.done())
            return await task

        self.assertFalse(self.loop.is_running())
        self.assertEqual(self.run_soon(probe()), "ran")
        self.assertFalse(self.loop.is_running())
        self.assertEqual(seen, [True, False])
        eager = asyncio.Task(asyncio.sleep(0), loop=self.loop, eager_start=True)
        # Not running: the eager start falls back to being scheduled.
        self.assertFalse(eager.done())
        self.run_soon(eager)
        self.assertTrue(eager.done())

    def test_call_soon_runs_in_fifo_order(self) -> None:
        calls = []
        for i in range(5):
            self.loop.call_soon(calls.append, i)
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()
        self.assertEqual(calls, [0, 1, 2, 3, 4])

    def test_callbacks_added_while_running_wait_for_next_iteration(self) -> None:
        calls = []

        def first():
            calls.append("first")
            self.loop.call_soon(calls.append, "nested")
            self.loop.stop()

        self.loop.call_soon(first)
        self.loop.call_soon(calls.append, "second")
        self.loop.run_forever()
        # stop() lets the current iteration finish but not the next one.
        self.assertEqual(calls, ["first", "second"])
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()
        self.assertEqual(calls, ["first", "second", "nested"])

    def test_cancelled_handle_does_not_run(self) -> None:
        calls = []
        handle = self.loop.call_soon(calls.append, 1)
        handle.cancel()
        self.assertTrue(handle.cancelled())
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()
        self.assertEqual(calls, [])

    def test_timers_fire_in_time_order(self) -> None:
        calls = []
        self.loop.call_later(0.03, calls.append, 3)
        self.loop.call_later(0.01, calls.append, 1)
        self.loop.call_at(self.loop.time() + 0.02, calls.append, 2)
        self.loop.call_later(0.04, self.loop.stop)
        start = time.monotonic()
        self.loop.run_forever()
        self.assertEqual(calls, [1, 2, 3])
        self.assertGreaterEqual(time.monotonic() - start, 0.04)

    def test_timer_handle_reports_when(self) -> None:
        when = self.loop.time() + 10
        handle = self.loop.call_at(when, lambda: None)
        self.assertEqual(handle.when(), when)
        handle.cancel()

    def test_many_cancelled_timers_are_compacted(self) -> None:
        handles = [self.loop.call_later(100, lambda: None) for _ in range(1000)]
        for handle in handles[:900]:
            handle.cancel()
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()
        self.assertFalse(any(h._scheduled for h in handles[:900]))
        self.assertTrue(all(h._scheduled for h in handles[900:]))

    def test_none_delay_is_rejected(self) -> None:
        with self.assertRaises(TypeError):
            self.loop.call_later(None, lambda: None)
        with self.assertRaises(TypeError):
            self.loop.call_at(None, lambda: None)

    def test_callbacks_run_in_their_context(self) -> None:
        var = contextvars.ContextVar("var", default="unset")
        seen = []
        context = contextvars.copy_context()
        context.run(var.set, "given")
        self.loop.call_soon(lambda: seen.append(var.get()), context=context)
        var.set("current")
        self.loop.call_soon(lambda: seen.append(var.get()))
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()
        self.assertEqual(seen, ["given", "current"])

    def test_callback_errors_go_to_the_exception_handler(self) -> None:
        reports = []
        self.loop.set_exception_handler(lambda loop, ctx: reports.append(ctx))

        def fail():
            raise ValueError("boom")

        handle = self.loop.call_soon(fail)
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()
        self.assertEqual(len(reports), 1)
        self.assertIsInstance(reports[0]["exception"], ValueError)
        self.assertIs(reports[0]["handle"], handle)
        self.assertIn("Exception in callback", reports[0]["message"])

    def test_keyboard_interrupt_propagates(self) -> None:
        calls = []

        def interrupt():
            self.loop.call_soon(calls.append, "new")
            raise KeyboardInterrupt

        self.loop.call_soon(interrupt)
        self.loop.call_soon(calls.append, "pending")
        with self.assertRaises(KeyboardInterrupt):
            self.loop.run_forever()
        self.assertFalse(self.loop.is_running())
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()
        self.assertEqual(calls, ["pending", "new"])

    def test_call_soon_threadsafe_wakes_the_loop(self) -> None:
        done = []

        def from_thread():
            time.sleep(0.05)
            self.loop.call_soon_threadsafe(done.append, "woken")
            self.loop.call_soon_threadsafe(self.loop.stop)

        thread = threading.Thread(target=from_thread)
        thread.start()
        self.loop.run_forever()
        thread.join()
        self.assertEqual(done, ["woken"])

    def test_closed_loop_rejects_callbacks(self) -> None:
        self.loop.close()
        self.assertTrue(self.loop.is_closed())
        with self.assertRaises(RuntimeError):
            self.loop.call_soon(lambda: None)
        with self.assertRaises(RuntimeError):
            self.loop.call_later(1, lambda: None)

    def test_close_releases_the_epoll_descriptor(self) -> None:
        before = _open_descriptors()
        loops = [bessemer_loop.new_event_loop() for _ in range(20)]
        for loop in loops:
            loop.close()
        # The loops are still referenced; their descriptors must be gone.
        self.assertLessEqual(_open_descriptors(), before)
        del loops

    def test_close_releases_the_embedded_runtime(self) -> None:
        def run_and_close(loop) -> None:
            loop._core_enable_runtime()
            loop.run_until_complete(asyncio.sleep(0))
            loop.close()

        # Tokio creates a process-wide socket pair once; count after it.
        run_and_close(bessemer_loop.new_event_loop())
        before = _open_descriptors()
        loops = [bessemer_loop.new_event_loop() for _ in range(20)]
        for loop in loops:
            run_and_close(loop)
        # The runtimes' reactors and epoll duplicates must be gone too.
        self.assertLessEqual(_open_descriptors(), before)
        del loops

    def test_embedded_runtime_reruns_a_reader_that_leaves_data(self) -> None:
        loop = bessemer_loop.new_event_loop()
        self.addCleanup(loop.close)
        loop._core_enable_runtime()
        reader, writer = socket.socketpair()
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        reader.setblocking(False)
        received = []

        async def main():
            done = loop.create_future()

            def on_readable():
                # One byte per call: the rest stays readable, with no new
                # edge on the loop's epoll descriptor.
                received.append(reader.recv(1))
                if len(received) == 3:
                    loop.remove_reader(reader.fileno())
                    done.set_result(None)

            loop.add_reader(reader.fileno(), on_readable)
            writer.send(b"abc")
            await asyncio.wait_for(done, 5)

        loop.run_until_complete(main())
        self.assertEqual(b"".join(received), b"abc")

    def test_embedded_runtime_sees_a_descriptor_left_ready_by_the_last_run(
        self,
    ) -> None:
        # The runtime watches the loop's poller edge-triggered. A descriptor
        # still readable when one run stops made its edge during that run;
        # the next run must find it without waiting for another event.
        loop = bessemer_loop.new_event_loop()
        self.addCleanup(loop.close)
        loop._core_enable_runtime()
        reader, writer = socket.socketpair()
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        reader.setblocking(False)
        calls = []

        def on_readable():
            # Reads nothing, so the socket stays readable, and stops the run.
            calls.append(time.monotonic())
            loop.stop()

        loop.add_reader(reader.fileno(), on_readable)
        writer.send(b"x")
        loop.run_forever()
        self.assertEqual(len(calls), 1)
        started = time.monotonic()
        guard = loop.call_later(30, loop.stop)
        loop.run_forever()
        guard.cancel()
        loop.remove_reader(reader.fileno())
        self.assertEqual(len(calls), 2)
        self.assertLess(calls[1] - started, 10)

    def test_embedded_runtime_serves_1000_sequential_requests_without_a_stall(
        self,
    ) -> None:
        loop = bessemer_loop.new_event_loop()
        self.addCleanup(loop.close)
        loop._core_enable_runtime()
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        client.setblocking(False)
        server.setblocking(False)
        requests = 1000
        replies = []
        started = time.monotonic()

        async def main():
            done = loop.create_future()

            def serve():
                data = server.recv(64)
                # Answered from a callback queued by the first, as a handler
                # that finishes after the loop has polled once more.
                loop.call_soon(server.send, b"R" * len(data))

            def receive():
                replies.append(client.recv(64))
                if len(replies) == requests:
                    done.set_result(None)
                else:
                    client.send(b"Q")

            loop.add_reader(server.fileno(), serve)
            loop.add_reader(client.fileno(), receive)
            client.send(b"Q")
            await asyncio.wait_for(done, 30)

        loop.run_until_complete(main())
        self.assertEqual(len(replies), requests)
        # A lost wake-up would cost a timeout; 1,000 exchanges take milliseconds.
        self.assertLess(time.monotonic() - started, 10)

    def test_embedded_runtime_serves_1000_sequential_requests_on_one_connection(
        self,
    ) -> None:
        loop = bessemer_loop.new_event_loop()
        self.addCleanup(loop.close)
        loop._core_enable_runtime()
        requests = 1000

        async def main():
            async def handle(reader, writer):
                try:
                    while await reader.readline():
                        writer.write(b"pong\n")
                        await writer.drain()
                finally:
                    writer.close()

            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            for _ in range(requests):
                writer.write(b"ping\n")
                self.assertEqual(
                    await asyncio.wait_for(reader.readline(), 5), b"pong\n"
                )
            writer.close()
            server.close()
            await server.wait_closed()

        loop.run_until_complete(main())

    def test_embedded_runtime_runs_a_reader_while_a_task_yields_with_sleep_0(
        self,
    ) -> None:
        # A task that keeps the ready queue non-empty must not hold off I/O:
        # the runtime's driver, which notices the loop's poller descriptor,
        # used to be polled only every 61 scheduler ticks (about 44 of these
        # iterations; the loop without a runtime and asyncio take one).
        loop = bessemer_loop.new_event_loop()
        self.addCleanup(loop.close)
        loop._core_enable_runtime()
        reader, writer = socket.socketpair()
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        reader.setblocking(False)
        state = {"iteration": 0, "sent": None, "seen": None}

        def on_readable():
            reader.recv(1)
            state["seen"] = state["iteration"]
            loop.remove_reader(reader.fileno())

        async def cooperate():
            while state["seen"] is None and state["iteration"] < 1000:
                # About a millisecond of work between yields; a slower
                # machine makes each iteration longer, never shorter.
                end = time.perf_counter() + 0.001
                while time.perf_counter() < end:
                    pass
                state["iteration"] += 1
                if state["iteration"] == 20:
                    writer.send(b"x")
                    state["sent"] = state["iteration"]
                await asyncio.sleep(0)

        loop.add_reader(reader.fileno(), on_readable)
        loop.run_until_complete(cooperate())
        self.assertIsNotNone(state["seen"], state)
        # Expected within one or two; the bound leaves room without
        # admitting the old behaviour.
        self.assertLessEqual(state["seen"] - state["sent"], 5, state)

    def test_debug_mode_checks_callbacks(self) -> None:
        self.loop.set_debug(True)
        self.assertTrue(self.loop.get_debug())

        async def coro():
            pass

        with self.assertRaises(TypeError):
            self.loop.call_soon(coro)

    def test_handle_cycles_are_collected(self) -> None:
        class Holder:
            pass

        holder = Holder()
        holder.handle = self.loop.call_later(100, lambda h=holder: h)
        ref = weakref.ref(holder)
        holder.handle.cancel()
        del holder
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()
        gc.collect()
        self.assertIsNone(ref())


class SlowCallbackTests(unittest.TestCase):
    """Debug mode logs slow callbacks as asyncio does, on the same logger."""

    PATTERN = r"Executing (<.*>) took (\d+\.\d{3}) seconds"

    @staticmethod
    def _slow_callback() -> None:
        time.sleep(0.06)

    def _scenario(self, new_loop, debug: bool, threshold: float = 0.02):
        """Run a slow call_soon, call_later and task step; return the log lines."""
        loop = new_loop()
        try:
            loop.set_debug(debug)
            loop.slow_callback_duration = threshold
            done = loop.create_future()

            async def task_step():
                self._slow_callback()  # The first step of the task blocks.
                await asyncio.sleep(0)

            def finish():
                done.set_result(None)

            loop.call_soon(self._slow_callback)
            loop.call_later(0.01, self._slow_callback)
            loop.call_later(0.2, finish)
            task = loop.create_task(task_step())
            with self.assertLogs("asyncio", "WARNING") as logs:
                # assertLogs needs one record; log a marker, ignored below.
                logging.getLogger("asyncio").warning("marker")
                loop.run_until_complete(done)
                loop.run_until_complete(task)
            return [
                record for record in logs.records if record.getMessage() != "marker"
            ]
        finally:
            loop.close()

    def test_slow_callbacks_are_logged_like_asyncio(self) -> None:
        expected = self._scenario(asyncio.new_event_loop, True)
        actual = self._scenario(bessemer_loop.new_event_loop, True)
        self.assertEqual(len(expected), 3)
        self.assertEqual(len(actual), len(expected))
        for record in actual:
            self.assertEqual(record.name, "asyncio")
            self.assertEqual(record.levelname, "WARNING")
            self.assertEqual(record.msg, "Executing %s took %.3f seconds")
            match = re.fullmatch(self.PATTERN, record.getMessage())
            self.assertIsNotNone(match, record.getMessage())
            self.assertGreaterEqual(float(match.group(2)), 0.02)

        def normalised(records):
            return sorted(
                re.sub(
                    r"when=[\d.]+|took [\d.]+|Task-\d+",
                    "#",
                    record.getMessage(),
                )
                for record in records
            )

        # The same callbacks, described in the same words, whichever loop ran them.
        self.assertEqual(normalised(actual), normalised(expected))

    def test_nothing_is_logged_when_debug_is_off(self) -> None:
        for new_loop in (asyncio.new_event_loop, bessemer_loop.new_event_loop):
            with self.subTest(loop=new_loop):
                loop = new_loop()
                try:
                    loop.slow_callback_duration = 0.001
                    loop.call_soon(self._slow_callback)
                    loop.call_soon(loop.stop)
                    with self.assertNoLogs("asyncio", "WARNING"):
                        loop.run_forever()
                finally:
                    loop.close()

    def test_fast_callbacks_stay_below_the_threshold(self) -> None:
        for new_loop in (asyncio.new_event_loop, bessemer_loop.new_event_loop):
            with self.subTest(loop=new_loop):
                loop = new_loop()
                try:
                    loop.set_debug(True)
                    loop.slow_callback_duration = 5.0
                    loop.call_soon(self._slow_callback)
                    loop.call_soon(loop.stop)
                    with self.assertNoLogs("asyncio", "WARNING"):
                        loop.run_forever()
                finally:
                    loop.close()

    def test_debug_can_be_turned_on_from_a_callback(self) -> None:
        loop = bessemer_loop.new_event_loop()
        try:
            loop.slow_callback_duration = 0.02
            loop.call_soon(loop.set_debug, True)
            loop.call_soon(self._slow_callback)
            loop.call_soon(loop.stop)
            with self.assertLogs("asyncio", "WARNING") as logs:
                loop.run_forever()
            self.assertEqual(len(logs.records), 1)
        finally:
            loop.close()


class TaskTests(LoopTestCase):
    def test_tasks_futures_and_sleep(self) -> None:
        async def child(i):
            await asyncio.sleep(0.001)
            return i * 2

        async def main():
            self.assertIs(asyncio.get_running_loop(), self.loop)
            future = self.loop.create_future()
            self.loop.call_later(0.001, future.set_result, "ok")
            results = await asyncio.gather(*(child(i) for i in range(10)))
            return await future, results

        self.assertEqual(self.run_soon(main()), ("ok", [i * 2 for i in range(10)]))

    def test_two_loops_bind_new_futures_and_tasks_to_their_own_loop(self) -> None:
        other = bessemer_loop.new_event_loop()
        self.addCleanup(other.close)
        first_future = self.loop.create_future()
        other_future = other.create_future()

        async def complete(future):
            future.set_result(asyncio.get_running_loop() is future.get_loop())
            return await future

        first_task = self.loop.create_task(complete(first_future))
        other_task = other.create_task(complete(other_future))
        self.assertIs(first_future.get_loop(), self.loop)
        self.assertIs(other_future.get_loop(), other)
        self.assertIs(first_task.get_loop(), self.loop)
        self.assertIs(other_task.get_loop(), other)
        self.assertTrue(self.loop.run_until_complete(first_task))
        self.assertTrue(other.run_until_complete(other_task))

    def test_task_options_and_factory_stay_independent_of_plain_tasks(self) -> None:
        marker = contextvars.ContextVar("task_options", default="unset")
        from_factory = []

        async def read():
            return marker.get(), asyncio.current_task().get_name()

        def factory(loop, coroutine, **kwargs):
            task = asyncio.Task(coroutine, loop=loop, **kwargs)
            from_factory.append(task)
            return task

        async def main():
            marker.set("ambient")
            plain_before = self.loop.create_task(read())
            explicit_context = contextvars.copy_context()
            explicit_context.run(marker.set, "explicit")
            explicit = self.loop.create_task(
                read(), context=explicit_context, name="configured", eager_start=True
            )
            self.assertTrue(explicit.done())
            plain_after = self.loop.create_task(read())
            self.loop.set_task_factory(factory)
            try:
                custom = self.loop.create_task(read())
            finally:
                self.loop.set_task_factory(None)
            values = await asyncio.gather(plain_before, explicit, plain_after, custom)
            return values, custom in from_factory

        values, used_factory = self.run_soon(main())
        self.assertTrue(used_factory)
        self.assertEqual(values[1], ("explicit", "configured"))
        for value in (values[0], values[2], values[3]):
            self.assertEqual(value[0], "ambient")
            self.assertNotEqual(value[1], "configured")

    def test_loop_is_collectable_after_future_and_task_creation_then_close(
        self,
    ) -> None:
        def used_loop():
            loop = bessemer_loop.new_event_loop()
            try:
                future = loop.create_future()
                task = loop.create_task(asyncio.sleep(0))
                loop.run_until_complete(task)
            finally:
                loop.close()
            self.assertIs(future.get_loop(), loop)
            self.assertIs(loop.create_future().get_loop(), loop)
            return weakref.ref(loop)

        reference = used_loop()
        gc.collect()
        self.assertIsNone(reference())

    def test_unclosed_loop_and_its_completed_work_are_collectable(self) -> None:
        def abandoned_loop():
            loop = bessemer_loop.new_event_loop()
            future = loop.create_future()
            task = loop.create_task(asyncio.sleep(0))
            loop.run_until_complete(task)
            return weakref.ref(loop), weakref.ref(future), weakref.ref(task)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            references = abandoned_loop()
            gc.collect()
        for reference in references:
            self.assertIsNone(reference())

    def test_task_factory_is_honoured(self) -> None:
        made = []

        def factory(loop, coro, **kwargs):
            task = asyncio.Task(coro, loop=loop, **kwargs)
            made.append(task)
            return task

        self.loop.set_task_factory(factory)

        async def main():
            return 1

        self.assertEqual(self.run_soon(main()), 1)
        self.assertEqual(len(made), 1)

    def test_cancellation_and_timeouts(self) -> None:
        async def main():
            with self.assertRaises(TimeoutError):
                async with asyncio.timeout(0.01):
                    await asyncio.sleep(10)
            task = asyncio.create_task(asyncio.sleep(10))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.run_soon(main())

    def test_run_in_executor(self) -> None:
        async def main():
            return await self.loop.run_in_executor(None, threading.get_ident)

        self.assertNotEqual(self.run_soon(main()), threading.get_ident())

    def test_policy_drives_asyncio_run(self) -> None:
        old = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(bessemer_loop.EventLoopPolicy())
        try:

            async def main():
                return type(asyncio.get_running_loop())

            self.assertIs(asyncio.run(main()), bessemer_loop.Loop)
        finally:
            asyncio.set_event_loop_policy(old)


class IoTests(LoopTestCase):
    def socketpair(self):
        a, b = socket.socketpair()
        a.setblocking(False)
        b.setblocking(False)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return a, b

    def test_add_and_remove_reader(self) -> None:
        a, b = self.socketpair()
        got = []

        def readable():
            got.append(b.recv(100))
            self.loop.remove_reader(b)
            self.loop.stop()

        self.loop.add_reader(b, readable)
        a.send(b"ping")
        self.loop.run_forever()
        self.assertEqual(got, [b"ping"])
        self.assertFalse(self.loop.remove_reader(b))

    def test_reader_and_writer_on_one_fd(self) -> None:
        a, b = self.socketpair()
        events = []

        def writable():
            events.append("w")
            self.loop.remove_writer(a)
            a.send(b"x")

        def readable():
            events.append("r")
            a.recv(10)
            self.loop.remove_reader(a)
            self.loop.stop()

        self.loop.add_reader(a, readable)
        self.loop.add_writer(a, writable)
        b.send(b"y")
        self.loop.run_forever()
        self.assertEqual(sorted(events), ["r", "w"])

    def test_replacing_a_reader_cancels_the_old_handle(self) -> None:
        a, _ = self.socketpair()
        first = self.loop._add_reader(a.fileno(), lambda: None)
        second = self.loop._add_reader(a.fileno(), lambda: None)
        self.assertTrue(first.cancelled())
        self.assertFalse(second.cancelled())
        self.assertTrue(self.loop._remove_reader(a.fileno()))

    def test_a_cancelled_reader_handle_is_unregistered_when_its_event_arrives(
        self,
    ) -> None:
        # asyncio removes a reader whose handle was cancelled directly when
        # its descriptor is next reported, instead of polling it for ever.
        a, b = self.socketpair()
        calls = []
        handle = self.loop._add_reader(b.fileno(), lambda: calls.append(1))
        handle.cancel()
        a.send(b"unread")
        for _ in range(3):
            self.loop.run_until_complete(asyncio.sleep(0.01))
        self.assertEqual(calls, [])
        self.assertEqual(self.loop._bessemer_io_state(b.fileno()), (False, False))

    def reused(self, closed: int):
        """A connected pair whose first socket has the closed number."""
        c, d = self.socketpair()
        if c.fileno() != closed:
            self.skipTest("the descriptor number was not reused")
        return c, d

    def test_a_reader_left_on_a_closed_socket_is_not_armed_for_the_next_owner(
        self,
    ) -> None:
        a, _peer = self.socketpair()
        stale = []
        old = self.loop._add_reader(a.fileno(), lambda: stale.append(1))
        number = a.fileno()
        a.close()  # without remove_reader
        b, b_peer = self.reused(number)
        writes = []

        def writable():
            writes.append(1)
            self.loop.remove_writer(b)

        # The new owner registers the other direction; the old reader must
        # not come back with it.
        self.loop.add_writer(b, writable)
        b_peer.send(b"data for b")
        for _ in range(3):
            self.loop.run_until_complete(asyncio.sleep(0.02))
        self.assertEqual(stale, [])
        self.assertEqual(writes, [1])
        self.assertTrue(old.cancelled())
        self.assertEqual(b.recv(100), b"data for b")
        self.assertEqual(self.loop._bessemer_io_state(b.fileno()), (False, False))

    def test_a_pending_sock_sendall_on_a_closed_socket_does_not_send_to_the_next_owner(
        self,
    ) -> None:
        a, _peer = self.socketpair()
        a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)

        async def main():
            sending = asyncio.ensure_future(self.loop.sock_sendall(a, b"A" * (4 << 20)))
            await asyncio.sleep(0.01)
            self.assertFalse(sending.done())
            number = a.fileno()
            a.close()
            b, b_peer = self.reused(number)
            self.loop.add_reader(b, lambda: None)
            await asyncio.sleep(0.05)
            self.loop.remove_reader(b)
            try:
                leaked = b_peer.recv(65536)
            except BlockingIOError:
                leaked = b""
            sending.cancel()
            return leaked

        self.assertEqual(self.run_soon(main()), b"")

    async def closed_while_pending(self, pending: asyncio.Future) -> None:
        """What a pending socket operation does once its socket is closed."""
        if sys.platform == "linux":
            # epoll and io_uring go on reporting the file a duplicate keeps
            # open, under the number the next socket now has: the operation
            # must fail as the call on a closed socket does.
            with self.assertRaises(OSError) as raised:
                await asyncio.wait_for(pending, 5)
            self.assertEqual(raised.exception.errno, errno.EBADF)
            return
        # kqueue drops a descriptor's filters when the descriptor is closed,
        # whatever else keeps the file open, so nothing wakes the operation
        # (as on asyncio's own loop). It must not have acted for the number's
        # next owner, which the callers check.
        _done, waiting = await asyncio.wait({pending}, timeout=0.5)
        self.assertEqual(waiting, {pending})
        pending.cancel()

    def test_a_pending_sock_recv_fails_once_its_socket_is_closed(self) -> None:
        # A duplicate keeps the closed socket's file open while the next
        # socket takes its number. The pending receive must fail as recv on a
        # closed socket does, or never run: not read the new owner's data.
        a, a_peer = self.socketpair()

        async def main():
            receiving = asyncio.ensure_future(self.loop.sock_recv(a, 100))
            await asyncio.sleep(0.01)
            duplicate = os.dup(a.fileno())
            self.addCleanup(os.close, duplicate)
            number = a.fileno()
            a.close()
            b, b_peer = self.reused(number)
            b_peer.send(b"SECRET-FOR-B")
            a_peer.send(b"for the closed socket")
            await self.closed_while_pending(receiving)
            return await asyncio.wait_for(self.loop.sock_recv(b, 100), 5)

        self.assertEqual(self.run_soon(main()), b"SECRET-FOR-B")

    def test_a_pending_sock_sendall_fails_once_its_socket_is_closed(self) -> None:
        a, a_peer = self.socketpair()
        a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)

        async def main():
            sending = asyncio.ensure_future(self.loop.sock_sendall(a, b"A" * (4 << 20)))
            await asyncio.sleep(0.01)
            duplicate = os.dup(a.fileno())
            self.addCleanup(os.close, duplicate)
            number = a.fileno()
            a.close()
            _b, b_peer = self.reused(number)
            # Room on the old file, which a poller that still reports it
            # shows as writable under the number b now has.
            while True:
                try:
                    a_peer.recv(1 << 20)
                except BlockingIOError:
                    break
            await self.closed_while_pending(sending)
            try:
                return b_peer.recv(65536)
            except BlockingIOError:
                return b""

        self.assertEqual(self.run_soon(main()), b"")

    def test_sock_recv_and_sendall(self) -> None:
        a, b = self.socketpair()
        payload = os.urandom(4 * 1024 * 1024)

        async def main():
            receiver = asyncio.ensure_future(self.read_exactly(b, len(payload)))
            await self.loop.sock_sendall(a, payload)
            return await receiver

        self.assertEqual(self.run_soon(main()), payload)
        self.assertEqual(self.loop._bessemer_io_state(a.fileno()), (False, False))
        self.assertEqual(self.loop._bessemer_io_state(b.fileno()), (False, False))

    def test_sock_sendall_snapshots_writable_buffers(self) -> None:
        async def send_and_mutate(a, b, view, filled):
            backing = bytearray(b"before")
            task = asyncio.create_task(self.loop.sock_sendall(a, view(backing)))
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            backing[:] = b"change"
            while filled:
                filled -= len(b.recv(filled))
            await asyncio.wait_for(task, 1)
            return await self.read_exactly(b, len(backing))

        for name, view in (
            ("bytearray", lambda data: data),
            ("memoryview", memoryview),
            ("readonly view", lambda data: memoryview(data).toreadonly()),
            ("signed-byte view", lambda data: memoryview(data).cast("b")),
        ):
            with self.subTest(name=name):
                a, b = self.socketpair()
                a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                filled = 0
                while True:
                    try:
                        filled += a.send(b"x" * 65536)
                    except BlockingIOError:
                        break
                self.assertEqual(
                    self.run_soon(send_and_mutate(a, b, view, filled)), b"before"
                )

    async def read_exactly(self, sock, n):
        chunks = []
        while n:
            chunk = await self.loop.sock_recv(sock, min(n, 65536))
            self.assertTrue(chunk)
            chunks.append(chunk)
            n -= len(chunk)
        return b"".join(chunks)

    def test_sock_recv_is_a_coroutine_and_cancellable(self) -> None:
        _, b = self.socketpair()

        async def main():
            task = asyncio.create_task(self.loop.sock_recv(b, 10))
            await asyncio.sleep(0.01)
            self.assertEqual(self.loop._bessemer_io_state(b.fileno()), (True, False))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(self.loop._bessemer_io_state(b.fileno()), (False, False))

        self.run_soon(main())

    def test_zero_length_recv_returns_at_once(self) -> None:
        _, b = self.socketpair()
        self.assertEqual(self.run_soon(self.loop.sock_recv(b, 0)), b"")

    def test_sock_recv_errors_are_os_errors(self) -> None:
        a, b = self.socketpair()
        a.setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00"
        )

        async def main():
            await self.loop.sock_sendall(b, b"unread")
            await asyncio.sleep(0.01)
            a.close()
            return await self.loop.sock_recv(b, 10)

        # A closed peer reads as EOF or a reset, never as a bare exception.
        try:
            self.assertEqual(self.run_soon(main()), b"")
        except ConnectionResetError as exc:
            self.assertEqual(exc.errno, 104)

    def test_sock_recv_of_an_enormous_size_returns_what_is_there(self) -> None:
        # asyncio raises MemoryError for a size it cannot allocate. A receive
        # may always return fewer bytes than asked, so the loop caps what it
        # asks the kernel for; it must never abort the process on the size.
        a, b = self.socketpair()

        async def main():
            await self.loop.sock_sendall(a, b"small")
            return await self.loop.sock_recv(b, 2**62)

        self.assertEqual(self.run_soon(main()), b"small")

    def test_sock_recv_on_a_blocking_socket_does_not_block_the_loop(self) -> None:
        a, b = self.socketpair()
        b.setblocking(True)

        async def main():
            receive = asyncio.ensure_future(self.loop.sock_recv(b, 10))
            # The loop keeps running other work while nothing has arrived.
            for _ in range(3):
                await asyncio.sleep(0.01)
            self.assertFalse(receive.done())
            await self.loop.sock_sendall(a, b"late")
            return await asyncio.wait_for(receive, 2)

        self.assertEqual(self.run_soon(main()), b"late")

    def test_sock_recv_rejects_blocking_socket_in_debug(self) -> None:
        a, _ = self.socketpair()
        a.setblocking(True)
        self.loop.set_debug(True)
        with self.assertRaises(ValueError):
            self.run_soon(self.loop.sock_recv(a, 10))

    def test_streams_server_round_trip(self) -> None:
        async def handle(reader, writer):
            writer.write((await reader.readline()).upper())
            await writer.drain()
            writer.close()

        async def main():
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"hello\n")
            line = await reader.readline()
            writer.close()
            await writer.wait_closed()
            server.close()
            await server.wait_closed()
            return line

        self.assertEqual(self.run_soon(main()), b"HELLO\n")

    def test_subprocess(self) -> None:
        async def main():
            proc = await asyncio.create_subprocess_exec(
                "sh", "-c", "echo hi", stdout=asyncio.subprocess.PIPE
            )
            out, _ = await proc.communicate()
            return out, proc.returncode

        self.assertEqual(self.run_soon(main()), (b"hi\n", 0))

    def test_signal_handler(self) -> None:
        got = []

        def on_signal():
            got.append("usr1")
            self.loop.stop()

        self.loop.add_signal_handler(signal.SIGUSR1, on_signal)
        self.addCleanup(self.loop.remove_signal_handler, signal.SIGUSR1)
        self.loop.call_later(0.01, os.kill, os.getpid(), signal.SIGUSR1)
        self.loop.call_later(5, self.loop.stop)
        self.loop.run_forever()
        self.assertEqual(got, ["usr1"])


class ServerTests(unittest.TestCase):
    """The server's workers on the Rust loop (``event_loop="bessemer"``)."""

    def test_short_timers_rearm_after_cancellation_and_ready_work(self) -> None:
        app = App()

        @app.get("/timers")
        async def timers():
            loop = asyncio.get_running_loop()
            calls = []
            for delay in (0.0001, 0.001, 0.00025, 0.02):
                future = loop.create_future()
                cancelled = loop.call_later(delay, calls.append, "cancelled")
                cancelled.cancel()
                started = loop.time()
                loop.call_later(delay, future.set_result, None)
                loop.call_soon(calls.append, "ready")
                await future
                self.assertGreaterEqual(loop.time() - started, delay)
                calls.append("timer")
            return {"calls": calls}

        with TestClient(app, server_options={"event_loop": "bessemer"}) as client:
            for _ in range(3):
                response = client.get("/timers")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"calls": ["ready", "timer"] * 4})

    def test_requests_streams_sync_handlers_and_background_work(self) -> None:

        app = App()
        done = threading.Event()
        seen = {}

        @app.get("/items/{item_id}")
        async def item(item_id: int, q: str = "x"):
            seen["loop"] = type(asyncio.get_running_loop())
            await asyncio.sleep(0.01)
            return {"id": item_id, "q": q}

        @app.get("/sync")
        def sync():
            return {"thread": threading.current_thread().name}

        @app.get("/stream")
        async def stream():
            async def chunks():
                for part in (b"a", b"b", b"c"):
                    await asyncio.sleep(0)
                    yield part

            return StreamingResponse(chunks())

        @app.get("/later")
        async def later(background: BackgroundTasks):
            background.add_task(done.set)
            return {"ok": True}

        with TestClient(app, server_options={"event_loop": "bessemer"}) as client:
            response = client.get("/items/7?q=y")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"id": 7, "q": "y"})
            self.assertIs(seen["loop"], bessemer_loop.Loop)
            self.assertEqual(client.get("/items/x").status_code, 422)
            self.assertEqual(client.get("/sync").status_code, 200)
            self.assertEqual(client.get("/stream").content, b"abc")
            self.assertEqual(client.get("/later").json(), {"ok": True})
            self.assertTrue(done.wait(5))

    @unittest.skipUnless(
        os.path.isdir("/proc/self/task"), "counts runtime threads through /proc"
    )
    def test_one_loop_serves_connections_on_its_own_thread(self) -> None:
        def runtime_threads() -> int:
            names = []
            for task in os.listdir("/proc/self/task"):
                try:
                    with open(f"/proc/self/task/{task}/comm") as comm:
                        names.append(comm.read().strip())
                except OSError:  # The thread has exited.
                    continue
            return sum(name.startswith("tokio-") for name in names)

        app = App()

        @app.get("/echo/{value}")
        async def echo(value: str):
            return {"value": value}

        before = runtime_threads()
        options = {"event_loop": "bessemer"}
        with TestClient(app, server_options=options) as client:
            for value in ("a", "b", "c"):
                self.assertEqual(client.get(f"/echo/{value}").json(), {"value": value})
            # No server runtime threads: the loop's own thread serves.
            self.assertEqual(runtime_threads(), before)
        # The default, "auto", is the same layout on Linux and macOS.
        with event_loop_env.shipped_default(), TestClient(app) as client:
            self.assertEqual(client.get("/echo/e").json(), {"value": "e"})
            self.assertEqual(runtime_threads(), before)

        if getattr(sys, "_is_gil_enabled", lambda: True)():
            # With a sync handler the default serves from the server's own
            # threads, beside Bessemer's loop, so no thread that serves
            # connections waits for the GIL a handler thread holds.
            mixed = App()
            seen = {}

            @mixed.get("/sync")
            def sync_route():
                return {}

            @mixed.get("/where")
            async def where():
                seen["loop"] = type(asyncio.get_running_loop())
                return {}

            with event_loop_env.shipped_default(), TestClient(mixed) as client:
                self.assertEqual(client.get("/sync").status_code, 200)
                self.assertEqual(client.get("/where").status_code, 200)
                self.assertIs(seen["loop"], bessemer_loop.Loop)
                self.assertGreater(runtime_threads(), before)
            # Naming the loop keeps it all on the loop's thread.
            with TestClient(mixed, server_options=options) as client:
                self.assertEqual(client.get("/sync").status_code, 200)
                self.assertEqual(runtime_threads(), before)
        # Asyncio serves from a separate runtime with its own threads.
        with TestClient(app, server_options={"event_loop": "asyncio"}) as client:
            self.assertEqual(client.get("/echo/d").json(), {"value": "d"})
            self.assertGreater(runtime_threads(), before)

    def test_several_loops_and_a_lifespan(self) -> None:

        events = []

        @asynccontextmanager
        async def lifespan(app):
            events.append(type(asyncio.get_running_loop()))
            yield
            events.append("stopped")

        app = App(lifespan=lifespan)

        @app.get("/loop")
        async def which():
            return {"loop": type(asyncio.get_running_loop()).__name__}

        options = {"event_loop": "bessemer", "loops": 2}
        with TestClient(app, server_options=options) as client:
            names = {client.get("/loop").json()["loop"] for _ in range(20)}
        self.assertEqual(names, {"Loop"})
        self.assertEqual(events, [bessemer_loop.Loop, "stopped"])

    def test_the_choice_is_checked(self) -> None:
        with self.assertRaises(ValueError):
            Worker(App(), event_loop="uvloop")
        worker = Worker(App(), event_loop="bessemer")
        try:
            self.assertIs(type(worker._loop), bessemer_loop.Loop)
        finally:
            worker.close()


class NativeServerOnTheRustLoopTests(unittest.TestCase):
    """The HTTP server's own connection tasks, woken through the Rust loop."""

    EVENT_LOOP: ClassVar[str] = "bessemer"

    APPLICATION = """
from bessemer import App

app = App()
app.health("/healthz")

@app.get("/json")
async def json_route():
    return {"ok": True}
"""

    def setUp(self) -> None:
        from test_native_integration import Server

        self.server = Server(
            application=self.APPLICATION,
            environment={"BESSEMER_EVENT_LOOP": self.EVENT_LOOP},
            extra_args=("--header-timeout", "1"),
        )
        self.addCleanup(self.server.close)

    def _connect(self) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.server.port), timeout=5)
        self.addCleanup(sock.close)
        return sock

    def _read_response(self, sock: socket.socket) -> bytes:
        data = b""
        while not data.endswith(b'{"ok":true}'):
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        return data

    def test_one_connection_serves_1000_sequential_requests_without_a_stall(
        self,
    ) -> None:
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.port, timeout=5
        )
        self.addCleanup(connection.close)
        started = time.monotonic()
        dates = set()
        for _ in range(1000):
            connection.request("GET", "/json")
            response = connection.getresponse()
            self.assertEqual(response.read(), b'{"ok":true}')
            self.assertEqual(response.status, 200)
            dates.add(response.getheader("date"))
        # A lost wake-up costs the whole socket timeout; 1,000 requests take
        # a fraction of a second.
        self.assertLess(time.monotonic() - started, 4)
        # The cached Date is a valid HTTP date, and never more than a few
        # distinct seconds over the run.
        self.assertTrue(all(parsedate_to_datetime(value) for value in dates))
        self.assertLess(len(dates), 6)

    def test_a_keep_alive_connection_is_idle_timed_from_its_last_response(
        self,
    ) -> None:
        # With a header timeout of 1 s, the timer of the next request starts
        # at the previous response. A head sent in three parts across about
        # 0.55 s still completes inside the timeout; the margin allows for
        # sleeps overshooting on loaded CI runners (macOS especially).
        sock = self._connect()
        for _ in range(3):
            sock.sendall(b"GET /json HTTP/1.1\r\nhost: a\r\n")
            time.sleep(0.4)
            sock.sendall(b"x-a: b")
            time.sleep(0.15)
            sock.sendall(b"\r\n\r\n")
            self.assertTrue(self._read_response(sock).startswith(b"HTTP/1.1 200"))

    def test_a_pause_over_the_header_timeout_closes_the_connection(self) -> None:
        sock = self._connect()
        sock.sendall(b"GET /json HTTP/1.1\r\nhost: a\r\n\r\n")
        self.assertTrue(self._read_response(sock).startswith(b"HTTP/1.1 200"))
        started = time.monotonic()
        # The idle connection is closed without a response once the timer
        # that began at the last response passes.
        self.assertEqual(sock.recv(4096), b"")
        waited = time.monotonic() - started
        self.assertGreater(waited, 0.5)
        self.assertLess(waited, 3)

    def test_a_flood_of_blank_lines_is_closed_at_the_header_timeout(self) -> None:
        sock = self._connect()
        chunk = b"\r\n" * 2048
        started = time.monotonic()
        closed = False
        while time.monotonic() - started < 4:
            try:
                sock.sendall(chunk)
            except OSError:
                closed = True
                break
            readable, _, _ = select.select([sock], [], [], 0)
            if readable:
                # Closed without a response; a reset also counts as closed.
                try:
                    closed = sock.recv(1) == b""
                except OSError:
                    closed = True
                break
        waited = time.monotonic() - started
        self.assertTrue(closed, "the flood was never cut off")
        self.assertGreater(waited, 0.8)
        self.assertLess(waited, 2.5)


class GilHeldBySyncHandlerTests(unittest.TestCase):
    """Native routes while a ``def`` handler holds the GIL in one C call.

    On the single-thread layout the thread that serves connections takes the
    GIL for every loop callback, so nothing is accepted, read or written until
    the call returns. With the default ``auto``, an application with a sync
    handler serves connections on the server's own I/O threads instead.
    """

    APPLICATION = """
from bessemer import App

app = App(openapi_url=None)
app.health("/healthz")

@app.get("/hold")
def hold(n: int):
    # One C call: the GIL is not released until it returns.
    return {"sum": sum(range(n))}
"""

    def _server(self, event_loop: str):
        from test_native_integration import Server

        server = Server(
            application=self.APPLICATION,
            environment={"BESSEMER_EVENT_LOOP": event_loop},
            extra_args=("--max-in-flight", "8", "--request-timeout", "30"),
        )
        self.addCleanup(server.close)
        return server

    def _layout_line(self, server) -> str:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            server.log.seek(0)
            for line in server.log.read().splitlines():
                if line.startswith("Bessemer worker "):
                    return line
            time.sleep(0.05)
        self.fail("the worker logged no layout line")

    def _health_during_hold(
        self, server, n: int
    ) -> tuple[float, list[tuple[float, float]]]:
        """How long the hold took, and native /healthz times during it.

        Each probe opens a new connection, so accepting is covered as well as
        serving, and records ``(connect, total)`` seconds. Probes are paced:
        back to back they open thousands of loopback connections a second,
        each leaving a client TIME_WAIT. macOS has 16,384 ephemeral ports and
        retransmits a lost SYN after one second, so a probe there once took
        1.00 s during a 0.91 s hold, longer than any wait for the GIL.
        """
        held: list[float] = []

        def hold() -> None:
            started = time.monotonic()
            status, _, _ = server.request("GET", f"/hold?n={n}")
            self.assertEqual(status, 200)
            held.append(time.monotonic() - started)

        thread = threading.Thread(target=hold)
        thread.start()
        time.sleep(0.1)
        health = []
        while thread.is_alive():
            started = time.monotonic()
            connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            try:
                connection.connect()
                connected = time.monotonic() - started
                connection.request("GET", "/healthz")
                response = connection.getresponse()
                response.read()
            finally:
                connection.close()
            health.append((connected, time.monotonic() - started))
            self.assertEqual(response.status, 200)
            time.sleep(0.01)
        thread.join()
        return held[0], health

    def test_default_serves_native_health_while_a_handler_holds_the_gil(self) -> None:
        server = self._server("auto")
        if not getattr(sys, "_is_gil_enabled", lambda: True)():
            # Nothing waits for a GIL, so the loop thread keeps serving.
            self.assertIn(
                "connections=loop-thread (GIL disabled)", self._layout_line(server)
            )
            return
        self.assertIn(
            "event_loop=bessemer loops=1 connections=io-threads "
            "(sync handler GET /hold)",
            self._layout_line(server),
        )
        # Size the call to about a second on this machine.
        n = 2_000_000
        while True:
            started = time.monotonic()
            server.request("GET", f"/hold?n={n}")
            if time.monotonic() - started > 0.1 or n > 2_000_000_000:
                break
            n *= 4
        n = int(n / max(time.monotonic() - started, 0.01))
        held, health = self._health_during_hold(server, n)
        if held < 0.5:
            self.skipTest(f"the call held the GIL for only {held:.2f} s")
        self.assertTrue(health, "no health request was made during the hold")
        # The I/O threads answer while the handler thread holds the GIL. On the
        # loop-thread layout the worst wait is most of the hold.
        connect, slowest = max(health, key=lambda probe: probe[1])
        self.assertLess(
            slowest,
            0.25,
            f"hold {held:.2f} s; slowest of {len(health)} probes spent "
            f"{connect:.3f} s connecting",
        )

    def test_explicit_bessemer_keeps_the_loop_thread(self) -> None:
        # The way to get the single-thread layout back for such an
        # application. Its native routes wait for the GIL during the hold;
        # that wait is the documented trade, so no time is asserted here.
        server = self._server("bessemer")
        self.assertIn(
            "connections=loop-thread (event_loop=bessemer)",
            self._layout_line(server),
        )
        self.assertEqual(server.request("GET", "/hold?n=1000")[0], 200)
        self.assertEqual(server.request("GET", "/healthz")[0], 200)


class BurstAdmissionOnTheRustLoopTests(unittest.TestCase):
    """Many connections that become readable at once on the Rust loop.

    The loop's body is a task of its runtime, so it was queued behind every
    connection task ready before it: each of them submitted a request (and
    took an admission permit) before the loop started any, and those over
    ``max_in_flight`` were refused with 503 although main's loop admitted
    them all. Even polled every ``event_interval`` (61) tasks, as main's loop
    was, the loop let up to 61 requests be admitted between its turns, so a
    lower limit refused the rest (main refused 232 of 512 at 32). A request
    that finds no permit while the loop on its thread has requests queued
    now yields to the loop and tries again.
    """

    CONNECTIONS = 512

    APPLICATION = """
import time

from bessemer import App

app = App()
app.health("/healthz")

@app.get("/block")
async def block():
    # Holds the loop's thread, so the burst arrives while nothing is read.
    time.sleep(0.5)
    return {"ok": True}

@app.get("/json")
async def json_route():
    return {"ok": True}
"""

    def test_a_burst_on_many_connections_stays_within_max_in_flight(self) -> None:
        self._burst(128)

    def test_a_burst_stays_within_a_low_max_in_flight(self) -> None:
        # The loop is hurried sooner when the limit leaves less headroom over
        # Tokio's scheduling cadence.
        self._burst(64)

    def test_a_burst_stays_within_a_limit_below_the_scheduling_cadence(self) -> None:
        # Fewer permits than the tasks Tokio runs between the loop's turns:
        # requests that find none wait for the loop instead of being refused.
        self._burst(48)

    def test_a_burst_stays_within_a_limit_of_32(self) -> None:
        self._burst(32)

    def _burst(self, max_in_flight: int) -> None:
        from test_native_integration import Server

        server = Server(
            application=self.APPLICATION,
            environment={"BESSEMER_EVENT_LOOP": "bessemer"},
            extra_args=(
                "--max-in-flight",
                str(max_in_flight),
                "--max-connections",
                "1024",
            ),
        )
        self.addCleanup(server.close)
        sockets = []
        for _ in range(self.CONNECTIONS):
            sock = socket.create_connection(("127.0.0.1", server.port), timeout=10)
            self.addCleanup(sock.close)
            sockets.append(sock)
        # Let the server accept them all while it is idle.
        time.sleep(0.3)
        blocker = threading.Thread(target=server.request, args=("GET", "/block"))
        blocker.start()
        self.addCleanup(blocker.join)
        time.sleep(0.15)
        for sock in sockets:
            sock.sendall(b"GET /json HTTP/1.1\r\nhost: a\r\n\r\n")
        statuses = []
        for sock in sockets:
            response = http.client.HTTPResponse(sock)
            response.begin()
            response.read()
            statuses.append(response.status)
        refused = statuses.count(503)
        self.assertEqual(
            refused, 0, f"{refused} of {self.CONNECTIONS} requests were refused"
        )
        self.assertEqual(statuses, [200] * self.CONNECTIONS)


class NativeServerOnTheAsyncioLoopTests(NativeServerOnTheRustLoopTests):
    """The same connection checks with the stock asyncio loop."""

    EVENT_LOOP = "asyncio"


if __name__ == "__main__":
    unittest.main()


def _io_uring_expected() -> bool:
    """Whether this process should be able to use io_uring: Linux with the
    sysctl allowing it and no seccomp filter (which might block it)."""
    try:
        with open("/proc/sys/kernel/io_uring_disabled") as sysctl:
            if sysctl.read().strip() != "0":
                return False
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("Seccomp:"):
                    return line.split()[1] == "0"
    except OSError:
        return False
    return False


def _io_uring_rings() -> int:
    count = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}") == "anon_inode:[io_uring]":
                count += 1
        except OSError:
            pass
    return count


class IoUringServerTests(unittest.TestCase):
    """The single-thread worker with ``io_backend="io_uring"``. Where io_uring
    is unavailable the server falls back to epoll and these still pass."""

    options: ClassVar[dict[str, str]] = {
        "event_loop": "bessemer",
        "io_backend": "io_uring",
    }

    def make_app(self) -> App:
        app = App()

        @app.get("/items/{item_id}")
        async def item(item_id: int, q: str = "x"):
            await asyncio.sleep(0)
            return {"id": item_id, "q": q}

        @app.get("/big")
        async def big(size: int):
            return StreamingResponse(iter([b"x" * size]))

        @app.post("/length")
        async def length(request: Request):
            body = await request.body()
            return {"length": len(body), "sum": sum(body) % 251}

        @app.get("/stream")
        async def stream():
            async def chunks():
                for part in (b"a", b"b", b"c"):
                    await asyncio.sleep(0)
                    yield part

            return StreamingResponse(chunks())

        @app.websocket("/ws")
        async def ws(websocket: WebSocket):
            await websocket.accept()
            text = await websocket.receive_text()
            await websocket.send_text(text.upper())
            await websocket.close()

        return app

    def test_requests_bodies_streams_and_websockets(self) -> None:
        with TestClient(self.make_app(), server_options=self.options) as client:
            if _io_uring_expected():
                self.assertGreaterEqual(_io_uring_rings(), 1)
            for i in range(50):
                response = client.get(f"/items/{i}?q=y")
                self.assertEqual(response.json(), {"id": i, "q": "y"})
            self.assertEqual(client.get("/items/x").status_code, 422)
            body = bytes(i % 256 for i in range(900_000))
            self.assertEqual(
                client.post("/length", content=body).json(),
                {"length": len(body), "sum": sum(body) % 251},
            )
            self.assertEqual(len(client.get("/big?size=3000000").content), 3_000_000)
            self.assertEqual(client.get("/stream").content, b"abc")
            with client.websocket_connect("/ws") as websocket:
                websocket.send_text("hello")
                self.assertEqual(websocket.receive_text(), "HELLO")

    def test_concurrent_connections_and_abandoned_requests(self) -> None:
        with TestClient(self.make_app(), server_options=self.options) as client:
            # Clients that send half a request, or a request, and vanish.
            for payload in (
                b"GET /items/1 HTTP/1.1\r\nHo",
                b"GET /items/1 HTTP/1.1\r\n\r\n",
            ):
                sock = socket.create_connection(("127.0.0.1", client._port))
                sock.sendall(payload)
                sock.close()

            def call(index: int) -> None:
                connection = http.client.HTTPConnection(
                    "127.0.0.1", client._port, timeout=10
                )
                try:
                    for round_ in range(20):
                        connection.request("GET", f"/items/{index}?q={round_}")
                        response = connection.getresponse()
                        self.assertEqual(
                            json.loads(response.read()), {"id": index, "q": str(round_)}
                        )
                finally:
                    connection.close()

            threads = [threading.Thread(target=call, args=(i,)) for i in range(32)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.assertEqual(client.get("/items/9").json(), {"id": 9, "q": "x"})
