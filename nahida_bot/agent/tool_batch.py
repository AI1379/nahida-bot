"""Run declared-safe tool segments with bounded fan-out and ordered results."""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, Awaitable, Callable, TypeVar, cast

from nahida_bot.agent.control import DUPLICATE_CALL_ID
from nahida_bot.agent.providers import ToolCall
from nahida_bot.core.task_runtime.stop import StopSignal

_Result = TypeVar("_Result")


async def _parallel_segment(
    calls: list[ToolCall],
    start: int,
    execute: Callable[[int, ToolCall], Awaitable[_Result]],
    limit: int,
) -> list[_Result]:
    if len(calls) == 1:
        # Keep task-local isolation and gather's cancellation semantics. A
        # single read needs neither a work queue nor a second cleanup wait.
        (result,) = await asyncio.gather(execute(start, calls[0]))
        return [result]
    pending = deque(enumerate(calls))
    results: list[_Result | None] = [None] * len(calls)

    async def worker() -> None:
        while pending:
            index, call = pending.popleft()
            results[index] = await execute(start + index, call)

    workers = [asyncio.create_task(worker()) for _ in range(min(limit, len(calls)))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    return cast(list[_Result], results)


async def execute_tool_batch(
    calls: list[ToolCall],
    *,
    execute: Callable[[ToolCall], Awaitable[_Result]],
    parallel_safe: Callable[[ToolCall], bool],
    limit: int,
    native_run: Any | None = None,
    step: int = 0,
) -> list[_Result]:
    """Keep the standalone single-call callback interface."""
    return await execute_indexed_batch(
        calls,
        execute=lambda _, call: execute(call),
        parallel_safe=parallel_safe,
        limit=limit,
        native_run=native_run,
        step=step,
    )


async def execute_indexed_batch(
    calls: list[ToolCall],
    *,
    execute: Callable[[int, ToolCall], Awaitable[_Result]],
    parallel_safe: Callable[[ToolCall], bool],
    limit: int,
    native_run: Any | None = None,
    step: int = 0,
    stop: StopSignal | None = None,
    cancel_unstarted: Callable[[int, ToolCall], Awaitable[_Result]] | None = None,
) -> list[_Result]:
    """Dispatch by original slot. Never call execute for a stopped suffix."""
    if limit < 1:
        raise ValueError("Tool concurrency limit must be positive")
    results: list[_Result] = []
    stopped = False

    async def checked(index: int, call: ToolCall) -> _Result:
        nonlocal stopped
        if not stopped and (stop is None or not stop.is_set()):
            return await execute(index, call)
        stopped = True
        if cancel_unstarted is None:
            raise RuntimeError("Stopped batch requires cancellation receipts")
        result = await cancel_unstarted(index, call)
        if native_run is not None:
            # This read belongs to an already granted parallel segment, but
            # the worker observed stop before starting this specific slot.
            native_run.receipt(step, index, call.call_id)
        return result

    dispatch = checked if stop is not None else execute
    if native_run is not None:
        # Plan within the executor's frozen registration scope. The run
        # releases the next segment only after all current receipts arrive.
        native_run.plan(
            step,
            [call.call_id for call in calls],
            [limit > 1 and parallel_safe(call) for call in calls],
            limit,
        )
        while True:
            grant = native_run.segment(
                step, stopped or (stop is not None and stop.is_set())
            )
            if grant is None:
                break
            start, end, workers = grant
            if workers:
                results.extend(
                    await _parallel_segment(calls[start:end], start, dispatch, workers)
                )
            else:
                results.append(await dispatch(start, calls[start]))
        # The final segment() also checks the last issued receipts. A stop
        # returns no further grant, but every unpublished slot still needs a pair.
        for index in range(len(results), len(calls)):
            if cancel_unstarted is None:
                raise RuntimeError("Stopped batch requires cancellation receipts")
            call = calls[index]
            results.append(await cancel_unstarted(index, call))
            native_run.cancelled_receipt(step, index, call.call_id)
        return results

    if len({call.call_id for call in calls}) != len(calls):
        raise ValueError(DUPLICATE_CALL_ID)
    start = 0
    for index, call in enumerate(calls):
        if limit > 1 and parallel_safe(call):
            continue
        if start < index:
            results.extend(
                await _parallel_segment(calls[start:index], start, dispatch, limit)
            )
        results.append(await dispatch(index, call))
        start = index + 1
    if start < len(calls):
        results.extend(await _parallel_segment(calls[start:], start, dispatch, limit))
    return results
