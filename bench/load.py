"""Lightweight fixed-concurrency HTTP load generator for the T2.6 overhead audit.

The generator runs in its own process and uses persistent HTTP/1.1 connections over
raw asyncio streams so its own CPU cost stays well below the target server's. It
measures latency only during the post-warmup window and records both the generator's
and (when ``--server-pid`` is given) the target process's CPU use over that exact
window so the audit can prove the server was the bottleneck.

    python bench/load.py --base-url http://127.0.0.1:8011 --clients 32 \
        --warmup-s 10 --measure-s 15 --server-pid 1234 --json-out result.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import psutil


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    path: str

    @property
    def host_header(self) -> str:
        return f"{self.host}:{self.port}"


def parse_target(base_url: str, path: str) -> Target:
    """Parse an ``http://host:port`` base URL plus a path into connection details."""
    parts = urlsplit(base_url)
    if parts.scheme != "http":
        raise ValueError(f"only http:// base URLs are supported, got {base_url!r}")
    if not parts.hostname:
        raise ValueError(f"base URL is missing a host: {base_url!r}")
    port = parts.port or 80
    clean_path = "/" + path.strip().lstrip("/")
    return Target(host=parts.hostname, port=int(port), path=clean_path)


def percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile over an already sorted, non-empty list."""
    if not sorted_values:
        raise ValueError("percentile needs at least one value")
    if not 0.0 <= pct <= 100.0:
        raise ValueError(f"pct must be in [0, 100], got {pct!r}")
    rank = max(1, math.ceil((pct / 100.0) * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def summarize_latencies(latencies_ms: list[float]) -> dict[str, float | int | None]:
    """Return count, p50, p99, mean and max for latency samples in milliseconds."""
    if not latencies_ms:
        return {"count": 0, "p50_ms": None, "p99_ms": None, "avg_ms": None, "max_ms": None}
    ordered = sorted(latencies_ms)
    return {
        "count": len(ordered),
        "p50_ms": round(percentile(ordered, 50.0), 4),
        "p99_ms": round(percentile(ordered, 99.0), 4),
        "avg_ms": round(sum(ordered) / len(ordered), 4),
        "max_ms": round(ordered[-1], 4),
    }


def _cpu_seconds(times: object) -> float:
    user = float(getattr(times, "user", 0.0))
    system = float(getattr(times, "system", 0.0))
    return user + system


def cpu_pct(start_times: object, end_times: object, elapsed_s: float) -> float:
    """Process CPU% on a one-core-is-100 scale over an elapsed wall interval."""
    if elapsed_s <= 0:
        raise ValueError("elapsed_s must be > 0")
    delta = _cpu_seconds(end_times) - _cpu_seconds(start_times)
    return round(max(0.0, delta) / elapsed_s * 100.0, 3)


class _Connection:
    """One persistent HTTP/1.1 keep-alive connection."""

    def __init__(self, target: Target, timeout_s: float) -> None:
        self.target = target
        self.timeout_s = timeout_s
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.request_bytes = (
            f"GET {target.path} HTTP/1.1\r\n"
            f"Host: {target.host_header}\r\n"
            "Connection: keep-alive\r\n"
            "Accept: */*\r\n"
            "\r\n"
        ).encode("ascii")

    async def open(self) -> None:
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.target.host, self.target.port),
            timeout=self.timeout_s,
        )
        sock = self.writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    async def close(self) -> None:
        writer, self.writer = self.writer, None
        self.reader = None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except (TimeoutError, ConnectionError, OSError):
                pass

    async def _read_response(self) -> tuple[int, dict[str, str]]:
        assert self.reader is not None
        header_block = await self.reader.readuntil(b"\r\n\r\n")
        lines = header_block.split(b"\r\n")
        status_parts = lines[0].split()
        if len(status_parts) < 2:
            raise ConnectionError(f"malformed HTTP status line: {lines[0]!r}")
        status = int(status_parts[1])
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line or b":" not in line:
                continue
            key, value = line.split(b":", 1)
            headers[key.decode("latin-1").strip().lower()] = (
                value.decode("latin-1").strip()
            )
        body_length = int(headers.get("content-length", "0") or "0")
        if body_length:
            await self.reader.readexactly(body_length)
        elif headers.get("transfer-encoding", "").lower() == "chunked":
            await self._drain_chunked()
        return status, headers

    async def _drain_chunked(self) -> None:
        assert self.reader is not None
        while True:
            size_line = await self.reader.readuntil(b"\r\n")
            size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                await self.reader.readuntil(b"\r\n")
                return
            await self.reader.readexactly(size + 2)

    async def request(self) -> tuple[float, int, bool]:
        """Send one request; return (latency_ms, status, should_reopen)."""
        if self.writer is None or self.writer.is_closing():
            await self.open()
        assert self.writer is not None
        started = time.perf_counter()
        self.writer.write(self.request_bytes)
        await self.writer.drain()
        status, headers = await asyncio.wait_for(
            self._read_response(), timeout=self.timeout_s
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        should_close = headers.get("connection", "").lower() == "close" or status >= 500
        return elapsed_ms, status, should_close


async def _worker(
    target: Target,
    timeout_s: float,
    state: dict[str, object],
    latencies: list[float],
    errors: list[str],
) -> None:
    conn = _Connection(target, timeout_s)
    try:
        while not state["stop"]:
            try:
                measured = bool(state["measuring"])
                latency_ms, status, should_close = await conn.request()
                if status != 200:
                    if measured:
                        errors.append(f"HTTP {status}")
                    if should_close:
                        await conn.close()
                    continue
                if measured and bool(state["measuring"]):
                    latencies.append(latency_ms)
            except (
                TimeoutError,
                OSError,
                ConnectionError,
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
            ) as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                await conn.close()
                if state["measuring"]:
                    await asyncio.sleep(0.001)
                if state["stop"]:
                    return
                try:
                    await conn.open()
                except (TimeoutError, OSError) as open_exc:
                    errors.append(f"reconnect {type(open_exc).__name__}: {open_exc}")
                    await asyncio.sleep(0.05)
    finally:
        await conn.close()


def _snapshot(proc: psutil.Process | None) -> object | None:
    if proc is None:
        return None
    try:
        return proc.cpu_times()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def _safe_process(pid: int | None) -> psutil.Process | None:
    if pid is None:
        return None
    try:
        proc = psutil.Process(pid)
        proc.cpu_times()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None
    return proc


async def run_load(options: argparse.Namespace) -> dict[str, object]:
    target = parse_target(options.base_url, options.path)
    if options.clients < 1:
        raise ValueError("clients must be >= 1")
    if options.warmup_s < 0:
        raise ValueError("warmup-s must be >= 0")
    if options.measure_s <= 0:
        raise ValueError("measure-s must be > 0")
    if options.timeout_s <= 0:
        raise ValueError("timeout-s must be > 0")

    state: dict[str, object] = {"stop": False, "measuring": False}
    latencies: list[float] = []
    errors: list[str] = []
    process = psutil.Process()
    server = _safe_process(options.server_pid)

    workers = [
        asyncio.create_task(
            _worker(target, options.timeout_s, state, latencies, errors)
        )
        for _ in range(options.clients)
    ]
    # Let the persistent connections warm up if requested, then measure an exact window.
    if options.warmup_s > 0:
        await asyncio.sleep(options.warmup_s)

    gen_before = _snapshot(process)
    srv_before = _snapshot(server)
    measure_start_ns = time.time_ns()
    measure_started = time.perf_counter()
    state["measuring"] = True
    await asyncio.sleep(options.measure_s)
    state["measuring"] = False
    measure_ended = time.perf_counter()
    measure_end_ns = time.time_ns()
    gen_after = _snapshot(process)
    srv_after = _snapshot(server)
    elapsed_s = measure_ended - measure_started

    state["stop"] = True
    await asyncio.gather(*workers, return_exceptions=True)

    summary = summarize_latencies(latencies)
    gen_cpu = (
        cpu_pct(gen_before, gen_after, elapsed_s)
        if gen_before is not None and gen_after is not None
        else None
    )
    srv_cpu = (
        cpu_pct(srv_before, srv_after, elapsed_s)
        if srv_before is not None and srv_after is not None
        else None
    )
    count = int(summary["count"] or 0)
    return {
        "target": f"http://{target.host}:{target.port}{target.path}",
        "clients": options.clients,
        "warmup_s": options.warmup_s,
        "measure_s": options.measure_s,
        "elapsed_s": round(elapsed_s, 6),
        "measure_start_ns": measure_start_ns,
        "measure_end_ns": measure_end_ns,
        "requests": count,
        "errors": len(errors),
        "error_samples": errors[:5],
        "throughput_rps": round(count / elapsed_s, 3),
        "p50_ms": summary["p50_ms"],
        "p99_ms": summary["p99_ms"],
        "avg_ms": summary["avg_ms"],
        "max_ms": summary["max_ms"],
        "generator_cpu_pct": gen_cpu,
        "server_cpu_pct": srv_cpu,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fixed-concurrency HTTP load generator")
    parser.add_argument("--base-url", default="http://127.0.0.1:8011")
    parser.add_argument("--path", default="/fast")
    parser.add_argument("--clients", type=int, default=16)
    parser.add_argument("--warmup-s", type=float, default=10.0)
    parser.add_argument("--measure-s", type=float, default=15.0)
    parser.add_argument("--timeout-s", type=float, default=5.0)
    parser.add_argument("--server-pid", type=int, default=None)
    parser.add_argument("--json-out", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = asyncio.run(run_load(args))
    except (ValueError, OSError) as exc:
        print(f"bench/load.py: {exc}", file=sys.stderr)
        return 2
    payload = json.dumps(result, sort_keys=True, indent=2) + "\n"
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8", newline="\n")
    else:
        print(payload, end="")
    print(
        f"load: {result['throughput_rps']:.1f} req/s "
        f"p50={result['p50_ms']} ms p99={result['p99_ms']} ms "
        f"errors={result['errors']} gen_cpu={result['generator_cpu_pct']}% "
        f"srv_cpu={result['server_cpu_pct']}%",
        file=sys.stderr,
    )
    return 0 if int(result["errors"]) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
