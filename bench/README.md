# Benchmarks

Owner: Shreya. Produces the numbers required by the mid-project and final reviews.

- `overhead.py` — control vs attached throughput/p50/p99, 5 runs, medians, 100 Hz vs 1 kHz
- results recorded in `docs/overhead.md`

Rules for a credible number:

1. Same machine, same concurrency, warm up before measuring.
2. 5 runs per configuration; report the **median**, plus min/max.
3. Report the control run's variance, so "2%" is compared against noise, not zero.
4. Never benchmark the profiler while another profiling session is running.
