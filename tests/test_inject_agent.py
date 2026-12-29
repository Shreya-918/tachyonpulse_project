"""T2.3 guards: inject the target-side monitoring agent with ``sys.remote_exec``."""
from __future__ import annotations

import ast
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
CHAOS_RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.agent import monitor as monitor_module
from pulse.agent.inject import (
    BOOTSTRAP_TEMPLATE,
    MONITOR_PATH,
    AgentHello,
    InjectedAgent,
    InjectionError,
    _parse_hello,
    build_bootstrap_source,
    inject_agent,
)
from pulse.agent.pid_resolver import resolve

SLEEP_TARGET = """\
import os
import time

print(f"READY {os.getpid()}", flush=True)
deadline = time.monotonic() + __SECONDS__
while time.monotonic() < deadline:
    time.sleep(0.05)
"""

BLOCKED_TARGET = """\
import os
import time

print(f"READY {os.getpid()}", flush=True)
time.sleep(5)
"""

INSPECT_TEMPLATE = """\
import json
import os
import sys
import threading
import time

TOOL = __TOOL__
MARKER = __MARKER__

alive = False
deadline = time.monotonic() + 0.5
while time.monotonic() < deadline:
    alive = any(t.name == "pulse-agent" and t.is_alive() for t in threading.enumerate())
    if not alive:
        break
    time.sleep(0.01)

result = {
    "pid": os.getpid(),
    "has_monitoring": False,
    "tool": None,
    "events": None,
    "reacquired": False,
    "error": None,
    "agent_thread_alive": alive,
}
monitoring = getattr(sys, "monitoring", None)
result["has_monitoring"] = monitoring is not None
if monitoring is not None:
    try:
        result["tool"] = monitoring.get_tool(TOOL)
        result["events"] = monitoring.get_events(TOOL)
    except Exception as exc:
        result["error"] = "inspect: %s: %s" % (type(exc).__name__, exc)
    try:
        monitoring.use_tool_id(TOOL, "tp-probe")
        result["reacquired"] = True
        monitoring.free_tool_id(TOOL)
    except Exception as exc:
        result["error"] = "reacquire: %s: %s" % (type(exc).__name__, exc)

with open(MARKER, "w", encoding="utf-8") as handle:
    json.dump(result, handle)
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_healthy(base: str, proc: subprocess.Popen) -> None:
    deadline = time.perf_counter() + 15.0
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"target exited early with code {proc.returncode}")
        try:
            if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise AssertionError("chaos app did not become healthy in 15 s")


def kill_tree(pid: int) -> None:
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = proc.children(recursive=True) + [proc]
    for item in procs:
        try:
            item.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=5)


def agent_temp_dirs() -> set[Path]:
    return set(Path(tempfile.gettempdir()).glob("pulse-agent-*"))


def spawn_sleep_target(
    tmp_path: Path, seconds: float = 5.0, *, blocked: bool = False
) -> tuple[subprocess.Popen, int]:
    script = tmp_path / f"sleep_target_{seconds}_{blocked}.py"
    template = BLOCKED_TARGET if blocked else SLEEP_TARGET
    script.write_text(template.replace("__SECONDS__", repr(seconds)), encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line.startswith("READY "), line
    return proc, int(line.split()[1])


def inspect_monitoring(pid: int, tool_id: int, timeout_s: float = 5.0) -> dict:
    # The probe process writes marker.json; Windows can briefly hold a handle while
    # the directory is being torn down, so cleanup errors are safe to ignore.
    with tempfile.TemporaryDirectory(
        prefix="t23-probe-", ignore_cleanup_errors=True
    ) as temp_dir:
        marker = Path(temp_dir) / "marker.json"
        script = Path(temp_dir) / "inspect.py"
        source = INSPECT_TEMPLATE.replace("__TOOL__", repr(tool_id)).replace(
            "__MARKER__", repr(str(marker))
        )
        script.write_text(source, encoding="utf-8", newline="\n")
        started = time.perf_counter()
        sys.remote_exec(pid, str(script))
        deadline = started + timeout_s
        while time.perf_counter() < deadline:
            if marker.exists():
                payload = json.loads(marker.read_text(encoding="utf-8"))
                assert isinstance(payload, dict)
                return payload
            time.sleep(0.02)
    raise AssertionError(f"monitoring follow-up probe timed out after {timeout_s:g}s")


@pytest.fixture(scope="module")
def chaos():
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(CHAOS_RUN), "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        wait_healthy(base, proc)
        # run.py spawns the serving process; remote_exec must target the socket holder.
        yield resolve(port=port).pid, port, base
    finally:
        kill_tree(proc.pid)


def test_bootstrap_template_has_no_file_and_bakes_config() -> None:
    assert "__file__" not in BOOTSTRAP_TEMPLATE
    tree = ast.parse(BOOTSTRAP_TEMPLATE)
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert "__file__" not in names

    source = build_bootstrap_source(54321, "tok-abc", monitor_path=MONITOR_PATH)
    compile(source, "bootstrap", "exec")
    parsed = ast.parse(source)
    assert {
        node.id for node in ast.walk(parsed) if isinstance(node, ast.Name)
    }.isdisjoint({"__file__"})
    assert repr(str(MONITOR_PATH)) in source
    assert repr(54321) in source
    assert repr("tok-abc") in source
    for placeholder in ("__MONITOR_PATH__", "__PORT__", "__TOKEN__", "__HOST__"):
        assert placeholder not in source
    assert MONITOR_PATH.is_file()


def test_parse_hello_validates_token_pid_tool_and_error() -> None:
    good = {
        "type": "hello",
        "agent": "tachyonpulse-monitor",
        "version": 1,
        "pid": 1234,
        "thread": "MainThread",
        "python": "3.15.2",
        "tool_id": 4,
        "token": "secret-token",
    }
    hello = _parse_hello(good, expected_pid=1234, token="secret-token", latency_ms=12.5)
    assert hello == AgentHello(
        pid=1234,
        thread="MainThread",
        python="3.15.2",
        tool_id=4,
        agent="tachyonpulse-monitor",
        version=1,
        latency_ms=12.5,
    )

    with pytest.raises(InjectionError, match="token mismatch"):
        _parse_hello(good, expected_pid=1234, token="wrong", latency_ms=1.0)
    with pytest.raises(InjectionError, match="PID mismatch"):
        _parse_hello(good, expected_pid=9999, token="secret-token", latency_ms=1.0)
    with pytest.raises(InjectionError, match="token mismatch"):
        _parse_hello({**good, "token": b"bytes"}, expected_pid=1234, token="secret-token",
                     latency_ms=1.0)
    with pytest.raises(InjectionError, match="invalid tool_id"):
        _parse_hello({**good, "tool_id": 9}, expected_pid=1234, token="secret-token",
                     latency_ms=1.0)
    with pytest.raises(InjectionError, match="invalid tool_id"):
        _parse_hello({**good, "tool_id": True}, expected_pid=1234, token="secret-token",
                     latency_ms=1.0)
    with pytest.raises(InjectionError, match="boom"):
        _parse_hello(
            {"type": "error", "error": "boom"},
            expected_pid=1234,
            token="secret-token",
            latency_ms=1.0,
        )
    with pytest.raises(InjectionError, match="unexpected agent message"):
        _parse_hello({**good, "type": "other"}, expected_pid=1234, token="secret-token",
                     latency_ms=1.0)


def test_pick_tool_id_skips_claimed_ids() -> None:
    first = monitor_module.pick_tool_id()
    assert first is not None and 0 <= first < 6
    sys.monitoring.use_tool_id(first, "tp-test-claim")
    try:
        second = monitor_module.pick_tool_id()
        assert second is not None and second != first
    finally:
        sys.monitoring.free_tool_id(first)
    assert sys.monitoring.get_tool(first) is None


def test_inject_into_chaos_app_hello_detach_and_cleanup(chaos) -> None:
    pid, _port, base = chaos
    with inject_agent(pid, timeout_s=5.0) as agent:
        assert isinstance(agent, InjectedAgent)
        hello = agent.hello
        assert hello.pid == pid
        assert hello.thread == "MainThread"
        assert hello.python == "3.15.2"
        assert hello.agent == "tachyonpulse-monitor"
        assert hello.version == 1
        assert 0 <= hello.tool_id < 6
        assert hello.latency_ms > 0
        assert hello.latency_ms < 2000.0
        assert agent.latency_ms == hello.latency_ms
        assert agent.closed is False
        assert agent.temp_dir.exists()
        assert httpx.get(f"{base}/health", timeout=2.0).status_code == 200

    tool_id = agent.hello.tool_id
    temp_dir = agent.temp_dir
    assert agent.closed is True
    assert agent.last_bye is not None
    assert agent.last_bye["type"] == "bye"
    assert agent.last_bye["ok"] is True
    assert agent.last_bye["pid"] == pid
    assert agent.last_bye["tool_id"] == tool_id
    assert agent.last_bye["error"] is None
    assert not temp_dir.exists()

    # Detach is idempotent.
    agent.detach()
    assert agent.last_bye["ok"] is True

    inspected = inspect_monitoring(pid, tool_id)
    assert inspected["pid"] == pid
    assert inspected["has_monitoring"] is True
    assert inspected["tool"] is None
    assert inspected["events"] == 0
    assert inspected["reacquired"] is True
    assert inspected["error"] is None
    assert inspected["agent_thread_alive"] is False
    assert httpx.get(f"{base}/health", timeout=2.0).status_code == 200


def test_blocker_events_live_blocks_fast_load_and_reattach(chaos) -> None:
    pid, _port, base = chaos
    with inject_agent(pid, timeout_s=5.0, block_threshold_ms=20.0) as agent:
        for _ in range(3):
            response = httpx.get(f"{base}/block", timeout=2.0)
            assert response.status_code == 200
            assert response.json() == {"slept_ms": 50}

        events: list[dict] = []
        deadline = time.perf_counter() + 2.0
        while len(events) < 3 and time.perf_counter() < deadline:
            event = agent.next_event(timeout_s=0.1)
            if event is None:
                continue
            assert event.get("type") == "blocker", event
            events.append(event)
        assert len(events) == 3, events
        assert len({event["id"] for event in events}) == 3
        for event in events:
            assert event["coro"] == "block"
            assert event["co_qualname"] == "block"
            assert event["await_chain"][-1] == "block"
            assert event["await_chain_qualnames"][-1] == "block"
            assert event["await_chain_files"][-1] == "app.py"
            assert len(event["await_chain_qualnames"]) == len(event["await_chain"])
            assert len(event["await_chain_files"]) == len(event["await_chain"])
            assert event["file"] == "app.py"
            assert event["line"] == 18
            assert event["threshold_ms"] == 20
            assert 40.0 <= event["blocked_ms"] <= 250.0, event
            assert isinstance(event["task"], str) and event["task"]
            assert isinstance(event["thread_id"], int) and event["thread_id"] > 0
            assert event["ts"].endswith("Z")

        # A yielding handler and /fast under concurrent load must not alert.
        assert httpx.get(f"{base}/wait", timeout=2.0).status_code == 200
        errors: list[object] = []

        def load_worker() -> None:
            with httpx.Client(timeout=5.0) as client:
                for _ in range(20):
                    try:
                        response = client.get(f"{base}/fast")
                        if response.status_code != 200:
                            errors.append(response.status_code)
                    except httpx.HTTPError as exc:
                        errors.append(repr(exc))

        threads = [threading.Thread(target=load_worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors, errors

        stray: list[dict] = []
        deadline = time.perf_counter() + 0.7
        while time.perf_counter() < deadline:
            event = agent.next_event(timeout_s=0.1)
            if event is not None:
                stray.append(event)
        assert stray == [], stray
    assert agent.last_bye is not None and agent.last_bye["ok"] is True

    # Attaching twice on the same target must reinstall monitoring and detect again.
    with inject_agent(pid, timeout_s=5.0, block_threshold_ms=10.0) as second:
        assert second.hello.pid == pid
        assert httpx.get(f"{base}/block", timeout=2.0).status_code == 200
        second_event = None
        deadline = time.perf_counter() + 2.0
        while second_event is None and time.perf_counter() < deadline:
            message = second.next_event(timeout_s=0.1)
            if message is not None:
                assert message.get("type") == "blocker", message
                second_event = message
        assert second_event is not None, "no blocker event after re-attaching"
        assert second_event["file"] == "app.py"
        assert second_event["line"] == 18
        assert second_event["threshold_ms"] == 10
    assert second.last_bye is not None and second.last_bye["ok"] is True

    inspected = inspect_monitoring(pid, second.hello.tool_id)
    assert inspected["tool"] is None
    assert inspected["events"] == 0
    assert inspected["reacquired"] is True
    assert inspected["agent_thread_alive"] is False
    assert inspected["error"] is None
    assert httpx.get(f"{base}/health", timeout=2.0).status_code == 200


def test_target_exit_after_hello_detected_promptly(tmp_path) -> None:
    proc, pid = spawn_sleep_target(tmp_path, seconds=30.0)
    agent = None
    try:
        agent = inject_agent(pid, timeout_s=5.0)
        assert agent.hello.pid == pid
        proc.kill()
        proc.wait(timeout=5.0)
        started = time.perf_counter()
        closed = agent.wait_closed(timeout_s=2.0)
        elapsed = time.perf_counter() - started
        assert closed is True
        assert elapsed < 1.5
        assert agent.closed is True
        assert agent.next_event(timeout_s=0.05) is None
        agent.detach()
        assert agent.last_bye is None
        assert not agent.temp_dir.exists()
    finally:
        if agent is not None:
            try:
                agent.detach()
            except InjectionError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_target_exit_before_hello_reports_clear_error(tmp_path) -> None:
    # A blocked main thread delays the injected script; killing the target before it
    # reaches its next safe point exercises the exit-before-hello path.
    proc, pid = spawn_sleep_target(tmp_path, seconds=10.0, blocked=True)
    before = agent_temp_dirs()
    result: dict[str, object] = {}

    def run_inject() -> None:
        started = time.perf_counter()
        try:
            result["agent"] = inject_agent(pid, timeout_s=5.0)
        except Exception as exc:  # noqa: BLE001 - recorded for assertions
            result["error"] = exc
        result["elapsed"] = time.perf_counter() - started

    worker = threading.Thread(target=run_inject, daemon=True)
    try:
        worker.start()
        time.sleep(0.3)
        kill_tree(proc.pid)
        worker.join(timeout=3.0)
        assert not worker.is_alive()
        agent = result.get("agent")
        if isinstance(agent, InjectedAgent):
            agent.detach()
        error = result.get("error")
        assert isinstance(error, InjectionError), result
        assert "exited before the agent connected" in str(error)
        assert float(result["elapsed"]) < 2.0
        assert agent_temp_dirs() == before
    finally:
        if proc.poll() is None:
            kill_tree(proc.pid)


def test_inject_times_out_when_target_main_thread_is_blocked(tmp_path) -> None:
    proc, pid = spawn_sleep_target(tmp_path, blocked=True)
    before = agent_temp_dirs()
    try:
        started = time.perf_counter()
        with pytest.raises(InjectionError, match="no agent connected within 0.4s"):
            inject_agent(pid, timeout_s=0.4)
        elapsed = time.perf_counter() - started
        assert elapsed < 1.8
        assert agent_temp_dirs() == before
    finally:
        kill_tree(proc.pid)


def test_inject_rejects_invalid_pid_and_dead_target() -> None:
    for bad_pid in (0, -5, True):
        with pytest.raises(ValueError, match="positive integer"):
            inject_agent(bad_pid)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="timeout_s must be > 0"):
        inject_agent(psutil.Process().pid, timeout_s=0)

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5.0)
    before = agent_temp_dirs()
    started = time.perf_counter()
    with pytest.raises(InjectionError, match="is not running"):
        inject_agent(proc.pid, timeout_s=1.0)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0
    assert agent_temp_dirs() == before
