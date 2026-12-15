# pulse_fold (Rust accelerator)

A **standalone binary** (no PyO3, no ABI coupling). Python calls it with
`subprocess`; `PULSE_RUST=0` forces the Python implementation.

## CLI contract (must stay stable)

```
pulse_fold tree   < folded.txt  > tree.json      # C2 in, C3 out
pulse_fold diff --baseline a.json < b.folded > diff.json
pulse_fold --version
```

- Reads UTF-8 lines from stdin, writes one JSON document to stdout.
- Exit code 0 on success, non-zero with a message on stderr otherwise.
- Output for the same input must be **byte-identical** to the Python engine
  (validated by `tests/test_rust_engine.py`).

## Build

```
cargo build --release
```

Binary path: `rust/pulse_fold/target/release/pulse_fold(.exe)`.

Requires `rustup` with the `stable-x86_64-pc-windows-msvc` toolchain (plus the MSVC
build tools that Visual Studio provides). `rust/**/target/` is gitignored; `Cargo.lock`
is committed because this is a binary, not a library.

## Status

| Command | State |
|---|---|
| `tree` | implemented (T0.7) — C2 folded in, C3 tree out |
| `--version` | implemented (T0.7) |
| `diff` | planned (T3.4) — diff trees are built in Python first (T3.2) |

Exit codes: `0` success, `2` bad input (line number on stderr), never a partial tree on
stdout.
