"""Tiny load generator for the chaos target.

Hits the chosen paths in a loop from N concurrent asyncio clients and prints a
per-path latency summary. Used by demos and the T1.1 latency test.

    python load.py                                         # 1 client, /fast, 5 s
    python load.py --paths /fast,/block --clients 2 --duration 5
    python load.py --paths /block --duration 0             # one pass (smoke)
"""
from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
import time

import httpx


async def _client(
    client: httpx.AsyncClient,
    base: str,
    paths: list[str],
    timeout: float,
    results: dict[str, list[float]],
    errors: list[str],
    stop: asyncio.Event | None,
) -> None:
    index = 0
    while True:
        if stop is not None and stop.is_set():
            break
        path = paths[index % len(paths)]
        index += 1
        started = time.perf_counter()
        try:
            response = await client.get(f"{base}{path}", timeout=timeout)
            elapsed_ms = (time.perf_counter() - started) * 1000
            if response.status_code >= 400:
                errors.append(f"{path} -> HTTP {response.status_code}")
            else:
                results.setdefault(path, []).append(elapsed_ms)
        except httpx.HTTPError as exc:
            errors.append(f"{path} -> {type(exc).__name__}: {exc}")
        if stop is None and index >= len(paths):
            break


async def _run(args: argparse.Namespace) -> int:
    base = args.base_url.rstrip("/")
    paths = ["/" + p.strip("/") for p in args.paths.split(",") if p.strip()]
    if not paths:
        print("no paths given", file=sys.stderr)
        return 2

    results: dict[str, list[float]] = {}
    errors: list[str] = []
    start = time.perf_counter()

    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=args.clients * 2)) as client:
        stop = asyncio.Event() if args.duration > 0 else None
        tasks = [
            asyncio.create_task(
                _client(client, base, paths, args.timeout, results, errors, stop)
            )
            for _ in range(args.clients)
        ]
        if stop is not None:
            await asyncio.sleep(args.duration)
            stop.set()
        await asyncio.gather(*tasks)

    elapsed = time.perf_counter() - start
    ok = sum(len(samples) for samples in results.values())
    total = ok + len(errors)
    print(f"total={total} ok={ok} errors={len(errors)} elapsed_s={elapsed:.2f}")

    for path in paths:
        samples = results.get(path, [])
        if not samples:
            continue
        ordered = sorted(samples)
        p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
        print(
            f"{path}: n={len(samples)} avg_ms={statistics.fmean(samples):.1f} "
            f"p95_ms={p95:.1f} max_ms={ordered[-1]:.1f}"
        )

    for error in errors[:5]:
        print(f"error: {error}", file=sys.stderr)
    return 0 if ok > 0 and not errors else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Load generator for the chaos target")
    parser.add_argument("--base-url", default="http://127.0.0.1:8011")
    parser.add_argument("--paths", default="/fast", help="comma-separated paths")
    parser.add_argument("--clients", type=int, default=1)
    parser.add_argument("--duration", type=float, default=5.0, help="seconds; 0 = one pass")
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args()
    if args.clients < 1:
        parser.error("--clients must be >= 1")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
