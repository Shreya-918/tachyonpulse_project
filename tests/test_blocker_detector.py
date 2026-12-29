"""T2.4 guards: event-loop blocker detection with ``sys.monitoring``.

The detector times only coroutine/async-generator segments (``PY_START``/``PY_RESUME``/
``PY_THROW`` -> ``PY_YIELD``/``PY_RETURN``/``PY_UNWIND``). A watchdog samples the frame
while a segment is running so the event points at the blocking line, not the return line.
Nested coroutines produce one alert (the innermost), and ``await asyncio.sleep`` yields
instead of blocking.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import psutil
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from pulse.agent import monitor as monitor_module
from pulse.agent.inject import _validate_threshold, build_bootstrap_source, inject_agent
from pulse.agent.monitor import BlockerDetector, MonitorAgent

MON = sys.monitoring
BLOCK_SECONDS = 0.05
C6_FIELDS = {
    "id",
    "coro",
    "co_qualname",
    "await_chain",
    "await_chain_qualnames",
    "await_chain_files",
    "blocked_ms",
    "threshold_ms",
    "file",
    "line",
    "ts",
    "thread_id",
    "task",
}


async def block_direct() -> None:
    time.sleep(BLOCK_SECONDS)  # noqa: ASYNC251 - deliberate event-loop block


async def nested_inner() -> None:
    time.sleep(BLOCK_SECONDS)  # noqa: ASYNC251 - deliberate event-loop block


async def nested_outer() -> None:
    await nested_inner()


async def nested_root() -> None:
    await nested_outer()


async def async_wait() -> None:
    await asyncio.sleep(0.06)


async def cancellable_block() -> None:
    try:
        await asyncio.sleep(10)
    finally:
        time.sleep(BLOCK_SECONDS)  # noqa: ASYNC251 - deliberate cleanup block


async def quick_cancel() -> None:
    await asyncio.sleep(10)


async def repeated_blocks() -> None:
    for _ in range(3):
        await block_direct()


class Worker:
    async def burn(self) -> None:
        time.sleep(BLOCK_SECONDS)  # noqa: ASYNC251 - deliberate event-loop block


async def class_method_block() -> None:
    await Worker().burn()


def line_of(func: object, needle: str) -> int:
    source, start = inspect.getsourcelines(func)
    offset = next(index for index, line in enumerate(source) if needle in line)
    return start + offset


@contextmanager
def running_agent(threshold_ms: float = 20.0) -> Iterator[MonitorAgent]:
    agent = MonitorAgent(0, "test-token", block_threshold_ms=threshold_ms)
    tool_id = agent._install_monitoring()
    assert tool_id is not None
    try:
        yield agent
    finally:
        cleanup_error = agent._remove_monitoring()
        assert cleanup_error is None
        assert MON.get_tool(tool_id) is None
        assert MON.get_events(tool_id) == 0


def one_event(agent: MonitorAgent) -> dict:
    events = agent.detector.drain_events()
    assert len(events) == 1, events
    return events[0]


def assert_c6_event(event: dict, *, threshold_ms: int, coro: str, line: int) -> None:
    assert C6_FIELDS <= set(event)
    assert event["type"] == "blocker"
    assert isinstance(event["id"], str) and event["id"].startswith("blk_")
    assert event["coro"] == coro
    assert event["co_qualname"] == coro
    assert event["await_chain"][-1] == coro
    assert event["await_chain_qualnames"][-1] == event["co_qualname"]
    assert len(event["await_chain_qualnames"]) == len(event["await_chain"])
    assert len(event["await_chain_files"]) == len(event["await_chain"])
    assert event["await_chain_files"][-1] == os.path.basename(__file__)
    assert event["threshold_ms"] == threshold_ms
    assert event["file"] == os.path.basename(__file__)
    assert event["line"] == line
    assert isinstance(event["blocked_ms"], float | int)
    assert event["blocked_ms"] > threshold_ms
    assert isinstance(event["thread_id"], int) and event["thread_id"] > 0
    assert isinstance(event["task"], str) and event["task"]
    assert event["ts"].endswith("Z")


def test_50ms_block_emits_one_c6_event_with_blocking_line() -> None:
    tid = threading.get_ident()
    with running_agent(20.0) as agent:
        asyncio.run(block_direct())
        event = one_event(agent)
    assert_c6_event(
        event,
        threshold_ms=20,
        coro="block_direct",
        line=line_of(block_direct, "time.sleep(BLOCK_SECONDS)"),
    )
    assert event["await_chain"] == ["block_direct"]
    assert event["thread_id"] == tid
    assert 40.0 <= event["blocked_ms"] <= 250.0


def test_nested_coroutines_produce_one_innermost_alert() -> None:
    with running_agent(20.0) as agent:
        asyncio.run(nested_root())
        event = one_event(agent)
        assert agent.detector.drain_events() == []
    assert_c6_event(
        event,
        threshold_ms=20,
        coro="nested_inner",
        line=line_of(nested_inner, "time.sleep(BLOCK_SECONDS)"),
    )
    assert event["await_chain"] == ["nested_root", "nested_outer", "nested_inner"]
    # The parent coroutines share the same blocked interval; no duplicate 100 ms event.
    assert event["blocked_ms"] < 90.0


def test_await_sleeping_is_not_a_blocker() -> None:
    with running_agent(20.0) as agent:
        asyncio.run(async_wait())
        assert agent.detector.drain_events() == []


def test_repeated_blocks_emit_one_event_each_without_duplicates() -> None:
    with running_agent(20.0) as agent:
        asyncio.run(repeated_blocks())
        events = agent.detector.drain_events()
    assert len(events) == 3, events
    assert len({event["id"] for event in events}) == 3
    for event in events:
        assert event["coro"] == "block_direct"
        assert event["file"] == os.path.basename(__file__)
        assert 40.0 <= event["blocked_ms"] <= 250.0


def test_class_method_event_carries_co_qualname_for_highlighting() -> None:
    with running_agent(20.0) as agent:
        asyncio.run(class_method_block())
        event = one_event(agent)
    assert event["coro"] == "burn"
    assert event["co_qualname"] == "Worker.burn"
    assert event["await_chain"] == ["class_method_block", "burn"]
    assert event["await_chain_qualnames"] == ["class_method_block", "Worker.burn"]
    assert event["await_chain_files"] == [
        os.path.basename(__file__),
        os.path.basename(__file__),
    ]
    assert event["line"] == line_of(Worker.burn, "time.sleep(BLOCK_SECONDS)")


def test_cancellation_uses_py_throw_and_captures_blocking_finally() -> None:
    async def scenario() -> None:
        task = asyncio.create_task(cancellable_block())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with running_agent(20.0) as agent:
        asyncio.run(scenario())
        event = one_event(agent)
        assert agent.detector.drain_events() == []
    assert_c6_event(
        event,
        threshold_ms=20,
        coro="cancellable_block",
        line=line_of(cancellable_block, "time.sleep(BLOCK_SECONDS)"),
    )
    assert event["await_chain"] == ["cancellable_block"]


def test_quick_cancellation_leaves_no_stale_timing_state() -> None:
    async def scenario() -> None:
        task = asyncio.create_task(quick_cancel())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await block_direct()

    with running_agent(20.0) as agent:
        asyncio.run(scenario())
        event = one_event(agent)
        assert agent.detector.drain_events() == []
    assert event["coro"] == "block_direct"
    assert 40.0 <= event["blocked_ms"] <= 250.0


def test_threshold_filters_blocks_and_is_reported() -> None:
    with running_agent(100.0) as agent:
        asyncio.run(block_direct())
        assert agent.detector.drain_events() == []

    with running_agent(5.0) as agent:
        asyncio.run(block_direct())
        event = one_event(agent)
    assert_c6_event(
        event,
        threshold_ms=5,
        coro="block_direct",
        line=line_of(block_direct, "time.sleep(BLOCK_SECONDS)"),
    )


def test_callbacks_disable_only_non_async_code_on_non_throw_events() -> None:
    detector = BlockerDetector(20.0)
    sync_code = (lambda: None).__code__
    async_code = block_direct.__code__

    for callback in (
        detector.on_start,
        detector.on_resume,
        detector.on_yield,
        detector.on_return,
    ):
        assert callback(sync_code, 0) is MON.DISABLE
    assert detector.on_unwind(sync_code, 0) is None
    assert detector.on_throw(sync_code, 0) is None

    assert detector.on_start(async_code, 0) is None
    assert detector.on_yield(async_code, 0) is None
    assert detector.on_resume(async_code, 0) is None
    assert detector.on_return(async_code, 0) is None
    assert detector.on_throw(async_code, 0) is None
    assert detector.on_unwind(async_code, 0) is None
    assert detector._stacks == {}


@pytest.mark.parametrize("bad_threshold", [0, -1, float("nan"), float("inf")])
def test_detector_and_bootstrap_reject_non_positive_threshold(bad_threshold: float) -> None:
    with pytest.raises(ValueError):
        BlockerDetector(bad_threshold)
    with pytest.raises(ValueError):
        _validate_threshold(bad_threshold)
    with pytest.raises(ValueError):
        build_bootstrap_source(1234, "token", block_threshold_ms=bad_threshold)


@pytest.mark.parametrize("bad_threshold", [True, False, "20", None])
def test_detector_and_bootstrap_reject_non_numeric_threshold(bad_threshold: object) -> None:
    with pytest.raises(TypeError):
        BlockerDetector(bad_threshold)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _validate_threshold(bad_threshold)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        build_bootstrap_source(1234, "token", block_threshold_ms=bad_threshold)  # type: ignore[arg-type]


def test_inject_rejects_invalid_threshold_before_remote_exec() -> None:
    with pytest.raises(ValueError, match="block_threshold_ms"):
        inject_agent(psutil.Process().pid, block_threshold_ms=0)
    with pytest.raises(ValueError, match="block_threshold_ms"):
        inject_agent(psutil.Process().pid, block_threshold_ms=float("nan"))


def test_bootstrap_bakes_custom_threshold() -> None:
    source = build_bootstrap_source(
        1234, "token", monitor_path="monitor.py", block_threshold_ms=12.5
    )
    assert "THRESHOLD_MS = 12.5" in source
    assert "__THRESHOLD_MS__" not in source


def test_reattach_restarts_disabled_events_and_detects_again() -> None:
    # Pre-disable the coroutine under the tool id the agent will pick; without
    # restart_events() on install, sys.monitoring would keep this code disabled.
    pre_tool = monitor_module.pick_tool_id()
    assert pre_tool is not None
    target_code = block_direct.__code__
    MON.use_tool_id(pre_tool, "tp-pre-disable")

    def disable_target(code: object, _offset: int, *_args: object) -> object:
        if code is target_code:
            return MON.DISABLE
        return None

    MON.register_callback(pre_tool, MON.events.PY_START, disable_target)
    MON.register_callback(pre_tool, MON.events.PY_RESUME, disable_target)
    MON.set_events(pre_tool, MON.events.PY_START | MON.events.PY_RESUME)
    try:
        asyncio.run(block_direct())
    finally:
        MON.set_events(pre_tool, 0)
        MON.register_callback(pre_tool, MON.events.PY_START, None)
        MON.register_callback(pre_tool, MON.events.PY_RESUME, None)
        MON.free_tool_id(pre_tool)

    agent = MonitorAgent(0, "test-token", block_threshold_ms=20.0)
    tool_id = agent._install_monitoring()
    assert tool_id == pre_tool
    try:
        asyncio.run(block_direct())
        event = one_event(agent)
    finally:
        assert agent._remove_monitoring() is None
    assert event["coro"] == "block_direct"
    assert event["file"] == os.path.basename(__file__)


def test_attach_detach_twice_reuses_clean_tool_and_still_detects() -> None:
    tool_ids: list[int] = []
    for threshold, expected in ((20.0, 20), (10.0, 10)):
        with running_agent(threshold) as agent:
            assert agent.tool_id is not None
            tool_ids.append(agent.tool_id)
            asyncio.run(block_direct())
            event = one_event(agent)
        assert_c6_event(
            event,
            threshold_ms=expected,
            coro="block_direct",
            line=line_of(block_direct, "time.sleep(BLOCK_SECONDS)"),
        )
    assert tool_ids[0] == tool_ids[1]
