# pulse_fold (Rust accelerator)

Owner: Shreya. A **standalone binary** (no PyO3, no ABI coupling). Python calls it with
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
