"""End-to-end Week 1 smoke test (T1.11).

Definition of done for the walking skeleton:

1. start the chaos target on a free port;
2. resolve its listening PID and run the real ``pulse attach`` CLI for 5 s while
   sending traffic to ``/block`` and ``/cpu``;
3. assert folded chunks exist and contain samples;
4. fold the chunks into a C3 tree with a positive root value that includes the
   deliberate ``app.py:block:18`` frame;
5. render the self-contained HTML report next to the session.

Usage::

    python scripts/smoke.py            # run + open report
    python scripts/smoke.py --no-open  # CI / headless
    python scripts/smoke.py --duration 2 --rate 500
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path

import httpx
import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pulse.engine.folded import FoldedParseError, parse_file
from pulse.engine.report import render_static
from pulse.engine.tasks import normalize_task_tree
from pulse.engine.tree import TreeNode, build_tree

CHAOS_RUN = ROOT / "targets" / "chaos_app" / "run.py"
SESSION_ID_RE = re.compile(r"^s_\d{8}T\d{6}_\d+$")
DEFAULT_DURATION_S = 5.0
DEFAULT_RATE_HZ = 1000
BLOCK_FRAME = "app.py:block:18"


class SmokeError(RuntimeError):
    """A smoke-test assertion failed."""


@dataclass(frozen=True)
class SmokeResult:
    """Everything the smoke test produced, returned for tests and callers."""

    session_id: str
    session_dir: Path
    report_path: Path
    tree: TreeNode
    folded_files: tuple[Path, ...]
    samples: int
    target_pid: int
    elapsed_s: float


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_healthy(base: str, proc: subprocess.Popen[bytes], timeout: float = 15.0) -> None:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise SmokeError(f"chaos app exited early with code {proc.returncode}")
        try:
            if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise SmokeError(f"chaos app did not become healthy within {timeout:g}s")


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


class Traffic(threading.Thread):
    """Keep the chaos app busy so the capture sees real stacks."""

    def __init__(self, base: str) -> None:
        super().__init__(daemon=True, name="pulse-smoke-traffic")
        self.base = base
        self._stop = threading.Event()

    def run(self) -> None:
        with httpx.Client(base_url=self.base, timeout=5.0) as client:
            while not self._stop.is_set():
                for path in ("/block", "/cpu", "/fast"):
                    if self._stop.is_set():
                        return
                    try:
                        client.get(path)
                    except httpx.HTTPError:
                        pass

    def stop(self) -> None:
        self._stop.set()
        self.join(timeout=5)


def find_new_session(out_root: Path, existing: set[str]) -> Path:
    if not out_root.is_dir():
        raise SmokeError(f"run root does not exist: {out_root}")
    created = sorted(
        entry
        for entry in out_root.iterdir()
        if entry.is_dir()
        and entry.name not in existing
        and SESSION_ID_RE.fullmatch(entry.name)
        and (entry / "session.json").is_file()
    )
    if len(created) != 1:
        names = ", ".join(path.name for path in created) or "none"
        raise SmokeError(f"expected one new session under {out_root}, found {names}")
    return created[0]


def tree_has_frame(tree: TreeNode, frame_name: str) -> bool:
    stack = [tree]
    while stack:
        node = stack.pop()
        if node["name"] == frame_name:
            return True
        stack.extend(node.get("children", []))
    return False


def load_folded_tree(session_dir: Path) -> tuple[TreeNode, tuple[Path, ...], int]:
    chunk_dir = session_dir / "chunks"
    folded_files = sorted(chunk_dir.glob("*.folded")) if chunk_dir.is_dir() else []
    if not folded_files:
        raise SmokeError(f"no folded chunks were written under {chunk_dir}")
    try:
        stacks = list(
            itertools.chain.from_iterable(parse_file(path) for path in folded_files)
        )
    except FoldedParseError as exc:
        raise SmokeError(f"cannot parse folded chunks: {exc}") from exc
    total = sum(count for _frames, count in stacks)
    if total <= 0:
        raise SmokeError("folded chunks contain zero samples")
    tree = normalize_task_tree(build_tree(stacks))
    if tree["value"] <= 0:
        raise SmokeError(f"tree root value is not positive: {tree['value']}")
    if tree["value"] != total:
        raise SmokeError(f"tree root value {tree['value']} != folded total {total}")
    return tree, tuple(folded_files), total


def run_smoke(
    *,
    out_root: str | Path | None = None,
    duration_s: float = DEFAULT_DURATION_S,
    rate_hz: int = DEFAULT_RATE_HZ,
    port: int | None = None,
    open_report: bool = True,
    require_block: bool = True,
) -> SmokeResult:
    if duration_s <= 0:
        raise ValueError("duration_s must be > 0")
    if rate_hz <= 0:
        raise ValueError("rate_hz must be > 0")

    root_out = Path(out_root) if out_root is not None else ROOT / "runs"
    root_out.mkdir(parents=True, exist_ok=True)
    existing = {entry.name for entry in root_out.iterdir() if entry.is_dir()}
    chosen_port = port or free_port()
    base = f"http://127.0.0.1:{chosen_port}"
    started = time.perf_counter()

    print(f"smoke: starting chaos app on {base}", flush=True)
    chaos = subprocess.Popen(
        [sys.executable, str(CHAOS_RUN), "--port", str(chosen_port), "--no-workers"],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    traffic: Traffic | None = None
    try:
        wait_healthy(base, chaos)
        traffic = Traffic(base)
        traffic.start()
        time.sleep(0.15)

        print(f"smoke: attaching for {duration_s:g}s at {rate_hz} Hz", flush=True)
        attach = subprocess.run(
            [
                sys.executable,
                "-m",
                "pulse",
                "attach",
                "--port",
                str(chosen_port),
                "--duration",
                f"{duration_s:g}",
                "--rate",
                str(rate_hz),
                "--out",
                str(root_out),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(60.0, duration_s + 30.0),
            check=False,
        )
        if attach.returncode != 0:
            detail = (attach.stderr or attach.stdout).strip()
            raise SmokeError(f"pulse attach failed (exit {attach.returncode}): {detail}")

        session_dir = find_new_session(root_out, existing)
        try:
            manifest = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SmokeError(f"cannot read manifest: {exc}") from exc
        if manifest.get("status") != "complete":
            raise SmokeError(f"session status is {manifest.get('status')!r}, expected 'complete'")

        tree, folded_files, samples = load_folded_tree(session_dir)
        if int(manifest.get("total_samples", 0)) <= 0:
            raise SmokeError("manifest total_samples is not positive")
        if require_block and not tree_has_frame(tree, BLOCK_FRAME):
            raise SmokeError(f"expected frame {BLOCK_FRAME!r} was not captured")

        report_path = session_dir / "report.html"
        html = render_static(
            tree,
            title=f"TachyonPulse smoke - {manifest['id']}",
            session_id=manifest["id"],
            pid=manifest["pid"],
            rate_hz=manifest["rate_hz"],
            captured_at=manifest["captured_at"],
            output=report_path,
        )
        if not report_path.is_file() or report_path.stat().st_size == 0:
            raise SmokeError(f"report was not written: {report_path}")
        if "FLAMEGRAPH_DATA" not in html:
            raise SmokeError("report HTML is missing the embedded flamegraph data")

        result = SmokeResult(
            session_id=manifest["id"],
            session_dir=session_dir,
            report_path=report_path,
            tree=tree,
            folded_files=folded_files,
            samples=samples,
            target_pid=int(manifest["pid"]),
            elapsed_s=time.perf_counter() - started,
        )
    finally:
        if traffic is not None:
            traffic.stop()
        kill_tree(chaos.pid)

    print(
        "smoke: OK\n"
        f"  session  {result.session_id}\n"
        f"  target   pid {result.target_pid}\n"
        f"  folded   {len(result.folded_files)} file(s), {result.samples} samples\n"
        f"  tree     root={result.tree['value']}\n"
        f"  block    {BLOCK_FRAME} captured\n"
        f"  report   {result.report_path}\n"
        f"  elapsed  {result.elapsed_s:.2f}s",
        flush=True,
    )
    if open_report and not os.environ.get("PULSE_NO_OPEN"):
        webbrowser.open(result.report_path.resolve().as_uri())
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=None, help="parent directory for the run (default: runs)")
    parser.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_DURATION_S,
        help=f"capture duration in seconds (default {DEFAULT_DURATION_S:g})",
    )
    parser.add_argument(
        "--rate",
        type=int,
        default=DEFAULT_RATE_HZ,
        help=f"sampling rate in Hz (default {DEFAULT_RATE_HZ})",
    )
    parser.add_argument("--port", type=int, default=None, help="chaos app port (default: free port)")
    parser.add_argument("--no-open", action="store_true", help="do not open the report in a browser")
    parser.add_argument(
        "--no-require-block",
        action="store_true",
        help="skip the app.py:block:18 assertion (debugging only)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        run_smoke(
            out_root=args.out,
            duration_s=args.duration,
            rate_hz=args.rate,
            port=args.port,
            open_report=not args.no_open,
            require_block=not args.no_require_block,
        )
    except (SmokeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"smoke: FAILED - {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
