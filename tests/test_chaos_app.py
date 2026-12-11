"""Guard the chaos target's shape.

The app is a test fixture: if a route disappears, or /block stops blocking, the
blocker demo silently stops proving anything.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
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
