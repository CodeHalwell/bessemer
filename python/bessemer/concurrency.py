"""Run blocking work off the event loop, as ``fastapi.concurrency`` does."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import warnings
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager
from typing import Any

_END = object()


async def _in_thread[T](func: Callable[[], T]) -> T:
    """Await ``func`` in a thread; on cancellation, wait for it to finish.

    Python cannot stop a running thread, so a cancelled request keeps its
    capacity slot (and its dependencies) until the blocking call returns,
    as Bessemer's own sync handlers do. Cancellation is then re-raised.
    """
    return await _wait_for_thread(asyncio.ensure_future(asyncio.to_thread(func)))


async def _wait_for_thread[T](work: asyncio.Future[T]) -> T:
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001 -- Cancellation wins below.
                break
        if not work.cancelled():
            work.exception()
        raise


async def run_in_threadpool[T](func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Call a blocking function in a thread and await its result.

    The caller's context variables (``current_request`` included) are
    visible in the thread.
    """
    return await _in_thread(functools.partial(func, *args, **kwargs))


async def iterate_in_threadpool[T](iterator: Iterable[T]) -> AsyncIterator[T]:
    """Iterate a blocking iterator, one ``next`` per thread call."""
    source: Iterator[T] = iter(iterator)
    while True:
        item = await _in_thread(functools.partial(next, source, _END))
        if item is _END:
            return
        yield item  # type: ignore[misc]


@functools.cache
def _exit_executor():
    from ._threads import ContextThreadPoolExecutor

    return ContextThreadPoolExecutor(
        max_workers=8, thread_name_prefix="bessemer-context-exit"
    )


@asynccontextmanager
async def contextmanager_in_threadpool[T](
    cm: AbstractContextManager[T],
) -> AsyncIterator[T]:
    """Release a synchronous resource even when every entry worker is waiting."""
    context = contextvars.copy_context()
    entered = False

    def enter():
        nonlocal entered
        value = context.run(cm.__enter__)
        entered = True
        return value

    async def exit_context(*args):
        work = asyncio.get_running_loop().run_in_executor(
            _exit_executor(), context.run, cm.__exit__, *args
        )
        return await _wait_for_thread(work)

    try:
        value = await _in_thread(enter)
    except asyncio.CancelledError as error:
        if entered:
            await exit_context(type(error), error, error.__traceback__)
        raise
    try:
        yield value
    except BaseException as error:
        if not await exit_context(type(error), error, error.__traceback__):
            raise
    else:
        await exit_context(None, None, None)


async def run_until_first_complete(*args: tuple[Callable, dict]) -> None:
    """Wait for the first coroutine to finish and await cancellation of its peers."""
    from .exceptions import FastAPIDeprecationWarning

    warnings.warn(
        "run_until_first_complete is deprecated",
        FastAPIDeprecationWarning,
        stacklevel=2,
    )
    if not args:
        return
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(func(**kwargs)) for func, kwargs in args]
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()


__all__ = [
    "asynccontextmanager",
    "contextmanager_in_threadpool",
    "iterate_in_threadpool",
    "run_in_threadpool",
    "run_until_first_complete",
]
