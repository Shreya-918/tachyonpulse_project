"""Guard the chaos target's shape.

The app is a test fixture: if a route disappears, or /block stops blocking, the
blocker demo silently stops proving anything.
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import inspect
import time
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "targets" / "chaos_app" / "app.py"

EXPECTED_ROUTES = {"/health", "/fast", "/block", "/wait", "/cpu", "/leak"}


def _load_app() -> ModuleType:
    spec = importlib.util.spec_from_file_location("chaos_app", APP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_all_demo_routes_exist() -> None:
    module = _load_app()
    routes = {route.path for route in module.app.routes}
    missing = EXPECTED_ROUTES - routes
    assert not missing, f"missing routes: {sorted(missing)}"


def test_block_is_async_and_blocks_on_line_18() -> None:
    module = _load_app()
    assert inspect.iscoroutinefunction(module.block), "/block must be async"

    tree = ast.parse(APP.read_text(encoding="utf-8"))
    block = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "block"
    )
    sleeps = [
        node
        for node in ast.walk(block)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "sleep"
    ]
    assert sleeps, "/block must call time.sleep to stay a blocker fixture"
    assert sleeps[0].lineno == 18, "docs/contracts.md pins the blocker frame at app.py:block:18"


def test_wait_yields_instead_of_blocking() -> None:
    module = _load_app()
    source = inspect.getsource(module.wait)
    assert "asyncio.sleep" in source, "/wait is the non-blocking contrast for the demo"


def test_health_reports_ok() -> None:
    module = _load_app()
    assert asyncio.run(module.health()) == {"ok": True, "status": "ok"}


def test_block_sleeps_for_about_50_ms() -> None:
    module = _load_app()
    started = time.perf_counter()
    result = asyncio.run(module.block())
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert result == {"slept_ms": 50}
    assert 45.0 <= elapsed_ms <= 500.0, elapsed_ms


def test_slow_variant_adds_a_hotspot_to_fast(monkeypatch) -> None:
    module = _load_app()
    monkeypatch.delenv("CHAOS_VARIANT", raising=False)
    normal = asyncio.run(module.fast())["value"]
    monkeypatch.setenv("CHAOS_VARIANT", "slow")
    slow = asyncio.run(module.fast())["value"]

    assert "def _slow_hotspot" in inspect.getsource(module)
    assert slow > normal, "CHAOS_VARIANT=slow must add work to /fast"


def test_workers_start_and_stop_with_the_lifespan(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.delenv("CHAOS_WORKERS", raising=False)
    module = _load_app()
    with TestClient(module.app) as client:
        assert client.get("/health").json()["ok"] is True
        names = module.running_workers()
        assert len(names) == 2, names
        assert all(name.startswith("chaos-worker-") for name in names)
    assert module.running_workers() == [], "workers must stop when the app shuts down"


def test_workers_can_be_disabled(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("CHAOS_WORKERS", "0")
    module = _load_app()
    with TestClient(module.app) as client:
        assert client.get("/health").status_code == 200
        assert module.running_workers() == []
