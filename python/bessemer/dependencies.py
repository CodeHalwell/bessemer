"""Execution of dependency graphs compiled during application startup."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary


@dataclass(frozen=True, eq=False)
class DependencyLimit:
    """One limit per declaration and running event loop."""

    maximum: int

    def semaphore(self) -> asyncio.BoundedSemaphore:
        loop = asyncio.get_running_loop()
        limits = getattr(loop, "_bessemer_dependency_limits", None)
        if limits is None:
            limits = loop._bessemer_dependency_limits = WeakKeyDictionary()
        if self not in limits:
            limits[self] = asyncio.BoundedSemaphore(self.maximum)
        return limits[self]


class DependencyStack(AsyncExitStack):
    """Exit function resources before streaming or running background work."""

    function: AsyncExitStack | None = None
    after_response = False

    def function_stack(self) -> AsyncExitStack:
        if self.function is None:
            self.function = AsyncExitStack()
        return self.function

    def unwind(self) -> AsyncExitStack:
        if self.function is not None:
            self.push_async_exit(self.function)
            self.function = None
        return self


class DependencyResolver:
    """Resolve a compiled graph with independent request and application caches."""

    def __init__(
        self,
        route,
        arguments,
        *,
        state,
        request,
        background,
        principal=None,
        invoke,
        future=None,
        request_stack,
        app_stack,
        app_cache,
    ) -> None:
        self.route = route
        self.arguments = arguments
        self.state = state
        self.request = request
        self.background = background
        self.principal = principal
        self.websocket = None
        self.invoke = invoke
        self.future = future
        self.request_stack = request_stack
        self.app_stack = app_stack
        self.app_cache = app_cache
        self.cache: dict[int, Any] = {}
        self.resolving: set[int] = set()

    async def binding(self, binding):
        if binding.kind == "input":
            return self.arguments[binding.key]
        if binding.kind == "state":
            return self.state
        if binding.kind == "request":
            return self.request
        if binding.kind == "principal":
            if self.principal is None:
                from .application import HTTPException

                # Only reachable on a jwt exclude_paths route.
                raise HTTPException(401, "Not authenticated")
            return self.principal
        if binding.kind == "websocket":
            return self.websocket
        if binding.kind == "background_tasks":
            return self.background
        if binding.kind == "security_scopes":
            from .security import SecurityScopes

            return SecurityScopes(list(binding.scopes))
        if binding.kind == "dependency":
            return await self._dependency(binding)
        raise RuntimeError("unknown compiled argument binding")

    async def arguments_for(self, plan) -> dict[str, Any]:
        # ``binding`` inlined for the common kinds, so each input or
        # dependency argument costs no extra coroutine.
        arguments: dict[str, Any] = {}
        for binding in plan.bindings:
            kind = binding.kind
            if kind == "input":
                arguments[binding.name] = self.arguments[binding.key]
            elif kind == "dependency":
                arguments[binding.name] = await self._dependency(binding)
            else:
                arguments[binding.name] = await self.binding(binding)
        return arguments

    def _dependency(self, binding):
        plan = self.route.dependencies[binding.dependency]
        if plan.kind in {"generator", "async_generator"} and (
            binding.scope == "request"
            or binding.scope is None
            and binding.concurrency is not None
        ):
            self.request_stack.after_response = True
        return self.resolve(
            binding.dependency,
            use_cache=binding.use_cache,
            limit=binding.concurrency,
        )

    async def resolve(
        self,
        dependency_id: int,
        *,
        use_cache: bool = True,
        limit: DependencyLimit | None = None,
    ):
        plan = self.route.dependencies[dependency_id]
        application = plan.scope == "app"
        cache = self.app_cache if application else self.cache
        # Application dependencies are shared per App: a mounted app's state
        # is its own, so the same callable gets its own instance there.
        key = (id(self.state), plan.key) if application else plan.request_key
        if use_cache and key in cache:
            for binding in plan.refresh:
                await self.binding(binding)
            return cache[key]
        if dependency_id in self.resolving:
            raise RuntimeError("compiled dependency graph contains a cycle")
        self.resolving.add(dependency_id)
        try:
            arguments = await self.arguments_for(plan)
            value = await self._invoke(plan, arguments, limit)
            cache.setdefault(key, value)
            return value
        finally:
            self.resolving.remove(dependency_id)

    async def _invoke(self, plan, arguments, limit):
        stack = self.app_stack if plan.scope == "app" else self.request_stack
        if plan.kind in {"generator", "async_generator"}:
            if plan.scope == "function":
                stack = self.request_stack.function_stack()
            if limit is not None:
                # LIFO cleanup releases capacity only after the generator exits.
                await stack.enter_async_context(limit.semaphore())
        elif limit is not None:
            async with limit.semaphore():
                return await self.invoke(plan, arguments, stack, self.future)
        return await self.invoke(plan, arguments, stack, self.future)
