"""Injected into a live process by spike_remote_exec.py (T0.5).

Remote-exec scripts get NO ``__file__``, NO argv, and no guaranteed ``__name__``.
Everything they need must be baked in as a literal before injection.

There is also no completion callback, so the handshake is this marker file.
"""
import json
import os
import platform
import sys
import threading
import time

OUTPUT = "__OUTPUT__"

payload = {
    "pid": os.getpid(),
    "thread": threading.current_thread().name,
    "python": platform.python_version(),
    "executable": sys.executable,
    "has_monitoring": hasattr(sys, "monitoring"),
    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}

with open(OUTPUT, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, indent=2)
