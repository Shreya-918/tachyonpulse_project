"""Run the FastAPI backend with uvicorn (``pulse serve``)."""
from __future__ import annotations

import argparse

import uvicorn


def run(host: str = "127.0.0.1", port: int = 8050) -> int:
    uvicorn.run("pulse.server.app:app", host=host, port=port)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the TachyonPulse backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8050)
    args = parser.parse_args(argv)
    return run(host=args.host, port=args.port)


if __name__ == "__main__":
    raise SystemExit(main())
