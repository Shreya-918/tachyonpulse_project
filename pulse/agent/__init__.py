"""Sampler engine package.

Owner: Shreya. Contains session lifecycle, PID resolution, the stdlib sampler wrapper,
the injected sys.monitoring agent, and the live chunk writer.

This package must not import ``pulse.engine`` or ``pulse.server`` (see docs/contracts.md C0).
"""
