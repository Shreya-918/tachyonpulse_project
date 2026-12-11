"""Busy-loop target used by spike_attach.py.

This is NOT product code. It exists so the sampler has a live process with a
predictable, easy-to-recognise CPU hot spot.

Run it directly to see it print its PID:

    python spikes/_target_busy.py
"""
from __future__ import annotations

import os
import threading

READY_PREFIX = "READY"

# Two distinct function names so the spike can prove that BOTH the main thread
# and a worker thread were sampled.
ITERATIONS = 250_000


def spike_hot_main(n: int = ITERATIONS) -> int:
    """CPU-bound work on the main thread."""
    total = 0
    for i in range(n):
        total += (i * i) % 7
    return total


def spike_hot_thread(n: int = ITERATIONS) -> int:
    """CPU-bound work on a background thread."""
    total = 0
    for i in range(n):
        total += (i * 3) % 11
    return total


def _thread_loop() -> None:
    while True:
        spike_hot_thread()


def main() -> None:
    threading.Thread(target=_thread_loop, name="spike-worker", daemon=True).start()
    print(f"{READY_PREFIX} {os.getpid()}", flush=True)
    while True:
        spike_hot_main()


if __name__ == "__main__":
    main()
