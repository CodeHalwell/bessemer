"""Real threads/spawned processes keep cancelled work inside CPU capacity."""

import asyncio
import concurrent.futures
import contextvars
import gc
import multiprocessing
import os
import pickle
import sys
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

from bessemer import App, HTTPException
from bessemer._offload import CPUOffload
from bessemer.executors import (
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    automatic_executor,
    process_initializer,
)

REQUEST = contextvars.ContextVar("cpu_executor_request", default="unset")


def add(value, *, increment=1):
    return value + increment


def fail():
    raise ValueError("CPU job failed")


def fail_timeout():
    raise TimeoutError("user function timed out")


def die():
    os._exit(1)


def identity():
    return os.getpid(), multiprocessing.get_start_method()


def change_context(value):
    previous = REQUEST.get()
    REQUEST.set(value)
    return previous


def touch(path):
    Path(path).touch()
    return "ran"


def gated(started, release):
    Path(started).touch()
    deadline = time.monotonic() + 15
    while not Path(release).exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("test did not release the CPU job")
        time.sleep(0.002)
    return "released"


def gated_failure(started, release):
    gated(started, release)
    raise ValueError("work failed after cancellation")


def refuse_to_start(cancellations):
    raise RuntimeError("this child cannot initialise")


class StartingPool(ProcessPoolExecutor):
    """Real spawned pools whose children run `initializer`, on a test clock."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.now = 1000.0
        self.built = 0
        self.initializer = refuse_to_start

    def clock(self):
        return self.now

    def create_pool(self, workers):
        self.built += 1
        context = multiprocessing.get_context("spawn")
        self.cancellations = context.Array("b", workers + self.max_pending)
        return concurrent.futures.ProcessPoolExecutor(
            max_workers=workers,
            mp_context=context,
            initializer=self.initializer,
            initargs=(self.cancellations,),
        )


class FakeProcessPool:
    def __init__(self, owner):
        self.owner = owner

    def submit(self, function, *args):
        from concurrent.futures.process import BrokenProcessPool

        future = concurrent.futures.Future()
        if self.owner.broken == "later":
            self.owner.held = future
        elif self.owner.broken:
            future.set_exception(BrokenProcessPool("a child failed to start"))
        else:
            future.set_result("done")
        return future

    def shutdown(self, wait=True, cancel_futures=False):
        pass


class FakeStartPool(ProcessPoolExecutor):
    """Pools that break as `broken` says, without processes, on a test clock."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.now = 1000.0
        self.built = 0
        self.broken = True

    def clock(self):
        return self.now

    def create_pool(self, workers):
        self.built += 1
        self.cancellations = [0] * (workers + self.max_pending)
        return FakeProcessPool(self)


async def marker(path):
    async with asyncio.timeout(10):
        while not Path(path).exists():
            await asyncio.sleep(0.002)


class PoolContract:
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.pool = self.executor_type(max_workers=1, max_pending=1)
        self.tasks, self.releases = [], []

    async def asyncTearDown(self):
        for release in self.releases:
            release.touch()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.pool.shutdown()
        self.directory.cleanup()

    def task(self, awaitable):
        task = asyncio.create_task(awaitable)
        self.tasks.append(task)
        return task

    async def blocked(self, name="job", function=gated):
        started, release = (
            self.root / (name + ".started"),
            self.root / (name + ".release"),
        )
        self.releases.append(release)
        task = self.task(self.pool.submit(function, str(started), str(release)))
        await marker(started)
        return task, release

    async def full(self):
        with self.assertRaises(HTTPException) as raised:
            await self.pool.submit(add, 1)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.headers["Retry-After"], "1")

    def loop_errors(self):
        loop = asyncio.get_running_loop()
        errors = []
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: errors.append(context))
        self.addCleanup(loop.set_exception_handler, previous_handler)
        return errors

    def assert_no_loop_errors(self, errors):
        self.assertEqual(
            [error.get("message") for error in errors],
            [],
            "cancelled CPU work must not report an unhandled Future error",
        )

    async def test_results_exceptions_and_capacity_recovery(self):
        self.assertEqual(await self.pool.submit(add, 40, increment=2), 42)
        with self.assertRaisesRegex(ValueError, "CPU job failed"):
            await self.pool.submit(fail)
        self.assertEqual(await self.pool.submit(add, 2), 3)

    async def test_idle_pool_does_not_retain_the_first_request_context(self):
        class Payload:
            pass

        payload = Payload()
        reference = weakref.ref(payload)
        token = REQUEST.set(payload)
        try:
            self.assertEqual(await self.pool.submit(add, 1), 2)
        finally:
            REQUEST.reset(token)
        del payload, token
        # The result arrives before the thread that ran the call has let go
        # of it, and without the GIL an object last released by another
        # thread is freed a little later still. Not retained means released
        # while the pool stays open and idle, not released at once.
        deadline = time.monotonic() + 5
        while True:
            # Drain Future hand-off callbacks before checking the pool.
            await asyncio.sleep(0)
            gc.collect()
            if reference() is None or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.01)
        self.assertIsNone(reference())

    async def test_queued_cancellation_skips_user_code_and_holds_capacity_until_dequeue(
        self,
    ):
        errors = self.loop_errors()
        running, release = await self.blocked()
        unwanted = self.root / "cancelled-function-ran"
        queued = self.task(self.pool.submit(touch, str(unwanted)))
        await asyncio.sleep(0)
        queued.cancel()
        await asyncio.sleep(0)
        self.assertFalse(queued.done())
        await self.full()
        release.touch()
        self.assertEqual(await running, "released")
        with self.assertRaises(asyncio.CancelledError):
            await queued
        self.assertFalse(unwanted.exists())
        self.assertEqual(await self.pool.submit(add, 1), 2)
        await asyncio.sleep(0)
        self.assert_no_loop_errors(errors)

    async def test_cancellation_wins_over_a_later_worker_exception_without_logging(
        self,
    ):
        errors = self.loop_errors()
        running, release = await self.blocked("failure", gated_failure)
        running.cancel()
        await asyncio.sleep(0)
        release.touch()
        with self.assertRaises(asyncio.CancelledError):
            await running
        self.assertEqual(await self.pool.submit(add, 1), 2)
        await asyncio.sleep(0)
        self.assert_no_loop_errors(errors)

    async def test_running_and_repeated_cancellation_hold_capacity(self):
        running, release = await self.blocked()
        queued_marker = self.root / "next-function-ran"
        queued = self.task(self.pool.submit(touch, str(queued_marker)))
        await asyncio.sleep(0)
        running.cancel()
        await asyncio.sleep(0)
        running.cancel()
        await asyncio.sleep(0)
        self.assertFalse(running.done())
        await self.full()
        release.touch()
        with self.assertRaises(asyncio.CancelledError):
            await running
        self.assertEqual(await queued, "ran")
        self.assertTrue(queued_marker.exists())
        self.assertEqual(await self.pool.submit(add, 1), 2)

    async def test_shutdown_waits_through_repeated_cancellation_and_pool_can_be_reused(
        self,
    ):
        running, release = await self.blocked()
        shutdown = self.task(self.pool.shutdown())
        await asyncio.sleep(0)
        shutdown.cancel()
        await asyncio.sleep(0)
        shutdown.cancel()
        await asyncio.sleep(0)
        self.assertFalse(shutdown.done())
        with self.assertRaisesRegex(RuntimeError, "shut down"):
            await self.pool.submit(add, 1)
        release.touch()
        self.assertEqual(await running, "released")
        with self.assertRaises(asyncio.CancelledError):
            await shutdown
        self.pool.configure(2)
        self.assertEqual(await self.pool.submit(add, 1), 2)

    async def test_nonwaiting_shutdown_cannot_reconfigure_running_work(self):
        running, release = await self.blocked()
        await self.pool.shutdown(wait=False)
        self.assertFalse(running.done())
        with self.assertRaisesRegex(RuntimeError, "running work"):
            self.pool.configure(1)
        release.touch()
        self.assertEqual(await running, "released")
        self.pool.configure(1)
        self.assertEqual(await self.pool.submit(add, 1), 2)

    async def test_automatic_size_divides_cpu_budget_across_api_processes(self):
        await self.pool.shutdown()
        self.pool = self.executor_type(max_pending=0)
        self.pool.configure(3)
        with patch("bessemer.executors.cpu_budget", return_value=6):
            first, release_first = await self.blocked("first")
            second, release_second = await self.blocked("second")
        await self.full()
        release_first.touch()
        release_second.touch()
        self.assertEqual(await first, "released")
        self.assertEqual(await second, "released")


class ThreadExecutorTests(PoolContract, unittest.IsolatedAsyncioTestCase):
    executor_type = ThreadPoolExecutor

    async def test_request_context_is_copied_and_worker_mutation_is_isolated(self):
        token = REQUEST.set("request-one")
        try:
            self.assertEqual(
                await self.pool.submit(change_context, "worker-private"), "request-one"
            )
            self.assertEqual(REQUEST.get(), "request-one")
        finally:
            REQUEST.reset(token)
        self.assertEqual(
            await self.pool.submit(change_context, "another-private"), "unset"
        )

    async def test_pool_can_be_shared_by_independent_event_loops(self):
        await self.pool.shutdown()
        self.pool = ThreadPoolExecutor(max_workers=2, max_pending=4)

        def caller(index):
            async def run():
                token = REQUEST.set(f"caller-{index}")
                try:
                    return [
                        await self.pool.submit(change_context, "private")
                        for _ in range(4)
                    ]
                finally:
                    REQUEST.reset(token)

            return asyncio.run(run())

        results = await asyncio.gather(
            *(asyncio.to_thread(caller, index) for index in range(4))
        )
        for index, values in enumerate(results):
            self.assertEqual(values, [f"caller-{index}"] * 4)

    async def test_late_cancellation_does_not_cancel_a_new_job_in_the_reused_slot(self):
        first, release_first = await self.blocked("first")
        second_started, release_second = (
            self.root / "second.started",
            self.root / "second.release",
        )
        self.releases.append(release_second)
        second = self.task(
            self.pool.submit(gated, str(second_started), str(release_second))
        )
        await asyncio.sleep(0)
        ran = self.root / "replacement-ran"
        admitted, finished = threading.Event(), threading.Event()
        results = []

        def other_loop():
            async def submit():
                await marker(second_started)
                task = asyncio.create_task(self.pool.submit(touch, str(ran)))
                await asyncio.sleep(0)
                admitted.set()
                return await task

            try:
                results.append(asyncio.run(submit()))
            except BaseException as error:  # noqa: BLE001 -- Report background-loop failures to the test.
                results.append(error)
            finally:
                finished.set()

        thread = threading.Thread(target=other_loop, daemon=True)
        thread.start()
        try:
            # Keep the original waiter paused while its job finishes and the
            # second event loop reuses that capacity behind the blocked job.
            release_first.touch()
            self.assertTrue(admitted.wait(2))
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            release_second.touch()
            self.assertEqual(await second, "released")
            self.assertTrue(await asyncio.to_thread(finished.wait, 2))
            self.assertEqual(results, ["ran"])
            self.assertTrue(ran.exists())
        finally:
            release_first.touch()
            release_second.touch()
            await asyncio.to_thread(thread.join, 2)

    async def test_async_functions_and_awaitable_results_are_rejected(self):
        async def asynchronous():
            return 1

        with self.assertRaisesRegex(TypeError, "synchronous"):
            await self.pool.submit(asynchronous)
        with self.assertRaisesRegex(TypeError, "synchronous"):
            await self.pool.submit(lambda: asynchronous())
        self.assertEqual(await self.pool.submit(add, 1), 2)


class ProcessExecutorTests(PoolContract, unittest.IsolatedAsyncioTestCase):
    executor_type = ProcessPoolExecutor

    async def test_processes_use_spawn_and_pickle_top_level_functions(self):
        pid, method = await self.pool.submit(identity)
        self.assertNotEqual(pid, os.getpid())
        self.assertEqual(method, "spawn")

    async def test_unpicklable_function_fails_without_losing_capacity(self):
        with self.assertRaises((AttributeError, TypeError, pickle.PicklingError)):
            await self.pool.submit(lambda: 1)
        self.assertEqual(await self.pool.submit(add, 1), 2)

    async def test_process_context_starts_clean_for_each_job(self):
        token = REQUEST.set("parent-private")
        try:
            self.assertEqual(
                await self.pool.submit(change_context, "child-private"), "unset"
            )
            self.assertEqual(
                await self.pool.submit(change_context, "next-private"), "unset"
            )
            self.assertEqual(REQUEST.get(), "parent-private")
        finally:
            REQUEST.reset(token)

    async def test_a_killed_child_does_not_break_the_executor_for_good(self):
        from concurrent.futures.process import BrokenProcessPool

        self.assertEqual(await self.pool.submit(add, 1), 2)
        capacity = len(self.pool.free)
        for _ in range(2):
            with self.assertRaises(BrokenProcessPool):
                await self.pool.submit(die)
            deadline = time.monotonic() + 30
            while len(self.pool.free) != capacity and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertEqual(len(self.pool.free), capacity)
            self.assertEqual(await self.pool.submit(add, 1), 2)
        self.assertEqual(len(self.pool.free), capacity)
        self.assertEqual(self.pool.pending, set())

    async def test_submit_leaves_the_first_broken_pool_callback_free_to_release(self):
        from concurrent.futures.process import BrokenProcessPool

        pool = FakeStartPool(max_workers=1, max_pending=1)
        pool.broken = "later"
        old, _ = pool.reserve(add, (), {})
        released = threading.Event()

        def fail_first_job():
            old.set_exception(BrokenProcessPool("failed during concurrent submit"))
            released.set()

        def submit_while_failing(*args):
            thread = threading.Thread(target=fail_first_job, daemon=True)
            thread.start()
            self.assertTrue(released.wait(2), "completion blocked by a submitting job")
            raise BrokenProcessPool("broken")

        try:
            with (
                patch.object(pool.pool, "submit", side_effect=submit_while_failing),
                self.assertRaises(BrokenProcessPool),
            ):
                pool.reserve(add, (), {})
            self.assertEqual(len(pool.free), 2)
            self.assertFalse(pool.pending)
        finally:
            await pool.shutdown()

    def test_a_job_submitted_while_a_broken_pool_fails_its_jobs_is_not_stuck(self):
        # concurrent.futures fails a broken pool's jobs one after another
        # while it holds the pool's shutdown lock, and each failure calls
        # release(), which takes the executor's lock. A new job submitted
        # between two of those failures used to shut the discarded pool down
        # under the executor's lock, and waited for ever. The scenario runs
        # on its own thread so that a deadlock fails this test, not the run.
        from concurrent.futures.process import BrokenProcessPool

        pool = ProcessPoolExecutor(max_workers=2, max_pending=4)
        pool.configure(1)
        release = pool.release
        first_failure = threading.Event()
        submitted = threading.Event()

        def release_then_wait(slot, work):
            release(slot, work)
            if pool.is_broken(work) and not first_failure.is_set():
                first_failure.set()
                # Holds concurrent.futures' manager thread, and the broken
                # pool's shutdown lock with it, until the new job is in.
                submitted.wait(20)

        pool.release = release_then_wait
        outcome = {}

        async def scenario():
            assert await pool.submit(add, 1) == 2
            # One job running, one that kills its process, two more queued.
            doomed = [
                asyncio.ensure_future(pool.submit(function, *arguments))
                for function, arguments in (
                    (time.sleep, (30,)),
                    (die, ()),
                    (time.sleep, (30,)),
                    (time.sleep, (30,)),
                )
            ]
            assert await asyncio.to_thread(first_failure.wait, 30)
            later = asyncio.ensure_future(pool.submit(add, 1))
            await asyncio.sleep(0)
            submitted.set()
            outcome["later"] = await later
            outcome["doomed"] = await asyncio.gather(*doomed, return_exceptions=True)
            outcome["free"] = len(pool.free)
            await pool.shutdown()

        def run():
            try:
                asyncio.run(scenario())
            except BaseException as error:  # noqa: BLE001 -- reported below.
                outcome["error"] = error

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(60)
        if thread.is_alive():
            # Let the two stuck threads go so the interpreter can exit.
            submitted.set()
            if pool.lock.locked():
                pool.lock.release()
            self.fail("a job submitted while a broken pool failed its jobs never ran")
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["later"], 2)
        self.assertEqual(len(outcome["doomed"]), 4)
        for result in outcome["doomed"]:
            self.assertIsInstance(result, BrokenProcessPool)
        self.assertEqual(outcome["free"], 2 + 4)

    async def test_a_rebuilt_pool_keeps_its_size_when_the_cpu_budget_shrinks(self):
        from concurrent.futures.process import BrokenProcessPool
        from unittest import mock

        pool = ProcessPoolExecutor(max_pending=2)
        pool.configure(1)
        try:
            with mock.patch("bessemer.executors.cpu_budget", return_value=3):
                self.assertEqual(await pool.submit(add, 1), 2)
            slots = len(pool.cancellations)
            capacity = len(pool.free)
            self.assertEqual(slots, 5)
            with self.assertRaises(BrokenProcessPool):
                await pool.submit(die)
            deadline = time.monotonic() + 30
            while len(pool.free) != capacity and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            # The slot numbers held in `free` index the pool's cancellation
            # flags, so a smaller budget must not shrink the rebuilt pool.
            with mock.patch("bessemer.executors.cpu_budget", return_value=1):
                for _ in range(capacity):
                    self.assertEqual(await pool.submit(add, 1), 2)
            self.assertEqual(len(pool.cancellations), slots)
            self.assertEqual(len(pool.free), capacity)
        finally:
            await pool.shutdown()

    async def test_a_pool_that_cannot_start_is_not_rebuilt_for_every_job(self):
        from concurrent.futures.process import BrokenProcessPool

        pool = StartingPool(max_workers=1, max_pending=4)
        pool.configure(1)
        capacity = 1 + 4
        try:
            # Every child fails to initialise: one pool, however many jobs.
            for _ in range(20):
                with self.assertRaises(BrokenProcessPool):
                    await pool.submit(add, 1)
            self.assertEqual(pool.built, 1)
            self.assertEqual(len(pool.free), capacity)
            # The rebuild waits a second, then two, doubling.
            pool.now += 0.9
            with self.assertRaises(BrokenProcessPool):
                await pool.submit(add, 1)
            self.assertEqual(pool.built, 1)
            pool.now += 0.2
            with self.assertRaises(BrokenProcessPool):
                await pool.submit(add, 1)
            self.assertEqual(pool.built, 2)
            pool.now += 1.9
            with self.assertRaises(BrokenProcessPool):
                await pool.submit(add, 1)
            self.assertEqual(pool.built, 2)
            # Once children start again, the next rebuild serves jobs.
            pool.initializer = process_initializer
            pool.now += 0.2
            self.assertEqual(await pool.submit(add, 1), 2)
            self.assertEqual(pool.built, 3)
            self.assertEqual(pool.backoff, 0)
            # A pool that has completed a job and then loses a child is
            # rebuilt by the next job, with no wait.
            with self.assertRaises(BrokenProcessPool):
                await pool.submit(die)
            self.assertEqual(await pool.submit(add, 1), 2)
            self.assertEqual(pool.built, 4)
            self.assertEqual(len(pool.free), capacity)
            self.assertEqual(pool.pending, set())
        finally:
            await pool.shutdown()

    async def test_the_rebuild_back_off_doubles_to_a_minute(self):
        from concurrent.futures.process import BrokenProcessPool

        pool = FakeStartPool(max_workers=2, max_pending=2)
        pool.configure(1)
        waits = []
        for _ in range(10):
            with self.assertRaises(BrokenProcessPool):
                await pool.submit(add, 1)
            waits.append(pool.retry_at - pool.now)
            # Many jobs during the wait build nothing.
            built = pool.built
            for _ in range(50):
                with self.assertRaises(BrokenProcessPool):
                    await pool.submit(add, 1)
            self.assertEqual(pool.built, built)
            pool.now = pool.retry_at
        self.assertEqual(waits, [1, 2, 4, 8, 16, 32, 60, 60, 60, 60])
        self.assertEqual(pool.built, 10)
        self.assertEqual(len(pool.free), 4)
        # The first job a pool completes resets the wait.
        pool.broken = False
        self.assertEqual(await pool.submit(add, 1), "done")
        self.assertEqual(pool.built, 11)
        pool.broken = True
        with self.assertRaises(BrokenProcessPool):
            await pool.submit(add, 1)
        self.assertEqual(pool.built, 11)
        # Rebuilt at once after a pool that worked; the new one breaks before
        # completing a job, so the wait starts again from one second.
        with self.assertRaises(BrokenProcessPool):
            await pool.submit(add, 1)
        self.assertEqual(pool.built, 12)
        self.assertEqual(pool.retry_at - pool.now, 1)
        # A pool that breaks long after it was built is rebuilt at once too.
        pool.now = pool.retry_at
        pool.broken = "later"
        job = asyncio.ensure_future(pool.submit(add, 1))
        await asyncio.sleep(0)
        self.assertEqual(pool.built, 13)
        pool.now += 61
        pool.held.set_exception(BrokenProcessPool("a child was killed"))
        with self.assertRaises(BrokenProcessPool):
            await job
        self.assertEqual(pool.retry_at, 0)
        pool.broken = False
        self.assertEqual(await pool.submit(add, 1), "done")
        self.assertEqual(pool.built, 14)
        self.assertEqual(len(pool.free), 4)
        await pool.shutdown()


class ExecutorValidationTests(unittest.TestCase):
    def test_worker_and_pending_sizes_are_bounded_integers(self):
        for executor in (ThreadPoolExecutor, ProcessPoolExecutor):
            for size in (0, -1, True, 1.5, "1", 257):
                with (
                    self.subTest(executor=executor.__name__, workers=size),
                    self.assertRaises(ValueError),
                ):
                    executor(max_workers=size)
            for size in (-1, True, 1.5, "1", 65537):
                with (
                    self.subTest(executor=executor.__name__, pending=size),
                    self.assertRaises(ValueError),
                ):
                    executor(max_pending=size)
            for size in (0, -1, True, 1.5):
                with (
                    self.subTest(executor=executor.__name__, processes=size),
                    self.assertRaises(ValueError),
                ):
                    executor().configure(size)


class FalseyExecutor:
    def __init__(self):
        self.closed = False

    def __bool__(self):
        return False

    async def submit(self, function, /, *args, **kwargs):
        return function(*args, **kwargs)

    async def shutdown(self, *, wait=True):
        self.closed = True


class DelayedCancellationExecutor(FalseyExecutor):
    def __init__(self):
        super().__init__()
        self.cancelled, self.release = asyncio.Event(), asyncio.Event()

    async def submit(self, function, /, *args, **kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            await self.release.wait()
            raise


class SuppressedCancellationExecutor(DelayedCancellationExecutor):
    async def submit(self, function, /, *args, **kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            await self.release.wait()
            return function(*args, **kwargs)


class AutomaticExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_processes_are_chosen_with_and_without_the_gil(self):
        # Threads were chosen without the GIL up to 1.0.0rc5. There a function
        # that reads objects the threads share can run several times slower
        # than in processes, so the choice no longer follows the interpreter.
        for gil in (True, False):
            with (
                self.subTest(gil=gil),
                patch.object(sys, "_is_gil_enabled", return_value=gil, create=True),
            ):
                executor = automatic_executor(2)
                self.assertIs(type(executor), ProcessPoolExecutor)
                self.assertEqual(executor.worker_processes, 2)
                self.assertIsNone(executor.pool, "no process starts before a job")

    async def test_the_automatic_executor_runs_a_job_in_another_process(self):
        executor = automatic_executor()
        try:
            pid, method = await executor.submit(identity)
        finally:
            await executor.shutdown()
        self.assertNotEqual(pid, os.getpid())
        self.assertEqual(method, "spawn")


class CPUOffloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_unmanaged_app_call_does_not_create_an_executor(self):
        app = App()
        with patch("bessemer._offload.automatic_executor") as factory:
            with self.assertRaisesRegex(RuntimeError, "running application worker"):
                await app.run_cpu(add, 1)
            factory.assert_not_called()

    async def test_falsey_custom_and_shared_executors_are_retained(self):
        custom, shared = FalseyExecutor(), FalseyExecutor()
        offload = CPUOffload(custom)
        self.assertIs(offload.configure(1, default=shared), shared)
        self.assertEqual(await offload.submit(add, (1,), {}, None), 2)
        await offload.shutdown()
        self.assertTrue(custom.closed)
        self.assertFalse(shared.closed)
        offload = CPUOffload(None)
        self.assertIs(offload.configure(1, default=shared), shared)
        self.assertEqual(await offload.submit(add, (2,), {}, None), 3)
        await offload.shutdown()
        self.assertTrue(shared.closed)

    async def test_user_timeout_error_is_not_mapped_to_http_timeout(self):
        pool = ThreadPoolExecutor(max_workers=1)
        offload = CPUOffload(pool)
        offload.configure(1)
        try:
            with self.assertRaisesRegex(TimeoutError, "user function timed out"):
                await offload.submit(fail_timeout, (), {}, 1)
            self.assertEqual(await offload.submit(add, (1,), {}, 1), 2)
        finally:
            await offload.shutdown()

    async def test_deadline_maps_to_504_after_executor_cancellation_cleanup(self):
        executor = DelayedCancellationExecutor()
        offload = CPUOffload(executor)
        offload.configure(1)
        task = asyncio.create_task(offload.submit(add, (1,), {}, 0.001))
        try:
            await asyncio.wait_for(executor.cancelled.wait(), 2)
            self.assertFalse(task.done())
            executor.release.set()
            with self.assertRaises(HTTPException) as raised:
                await task
            self.assertEqual(raised.exception.status_code, 504)
        finally:
            executor.release.set()
            await asyncio.gather(task, return_exceptions=True)
            await offload.shutdown()

    async def test_invalid_timeouts_and_shutdown_options_fail_before_work(self):
        pool = ThreadPoolExecutor(max_workers=1)
        offload = CPUOffload(pool)
        offload.configure(1)
        try:
            for timeout in (0, -1, True, float("inf"), float("nan"), "1"):
                with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                    await offload.submit(add, (1,), {}, timeout)
            with self.assertRaises(TypeError):
                await pool.shutdown(wait=1)
            self.assertEqual(await offload.submit(add, (1,), {}, None), 2)
        finally:
            await offload.shutdown()

    async def test_custom_executor_cannot_return_success_after_suppressing_timeout(
        self,
    ):
        executor = SuppressedCancellationExecutor()
        offload = CPUOffload(executor)
        offload.configure(1)
        task = asyncio.create_task(offload.submit(add, (1,), {}, 0.001))
        try:
            await asyncio.wait_for(executor.cancelled.wait(), 2)
            self.assertFalse(task.done())
            executor.release.set()
            with self.assertRaises(HTTPException) as raised:
                await task
            self.assertEqual(raised.exception.status_code, 504)
        finally:
            executor.release.set()
            await asyncio.gather(task, return_exceptions=True)
            await offload.shutdown()


if __name__ == "__main__":
    unittest.main()
