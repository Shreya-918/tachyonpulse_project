# pulse_fold – Rust Accelerator

## 1. Overview

`pulse_fold` is a standalone Rust binary developed to accelerate the data-processing operations of TachyonPulse.

It processes folded stack samples and converts them into a structured tree representation.

The Rust implementation is independent of Python's internal ABI and does not require PyO3.

## 2. Architecture

The Rust binary communicates with the Python application through standard input and output.

- Python prepares folded stack data.
- Python launches `pulse_fold` using `subprocess`.
- Rust reads the input from stdin.
- Rust processes the folded stack samples.
- Rust writes the resulting JSON document to stdout.
- Python receives and uses the generated output.

This design keeps the Rust component independent and easy to test.

## 3. CLI Commands

### Tree generation

`pulse_fold tree`

Reads C2 folded stack data from stdin and generates a C3 tree JSON document.

### Version information

`pulse_fold --version`

Displays the binary version.

### Diff processing

`pulse_fold diff --baseline a.json`

Planned for T3.4. Python currently prepares the differential trees.

## 4. Python Fallback

TachyonPulse supports both Rust and Python implementations.

Setting `PULSE_RUST=0` forces the Python implementation.

This fallback ensures that profiling functionality remains available even when the Rust binary is unavailable.

## 5. Error Handling

The binary follows a predictable error-handling contract.

- Exit code `0`: Successful execution.
- Exit code `2`: Invalid input.
- Error messages are written to stderr.
- Invalid input includes the relevant line number.
- Partial tree output is never written to stdout.

## 6. Building the Binary

Navigate to the Rust project directory and execute:

`cargo build --release`

The optimized binary is generated under:

`target/release/pulse_fold.exe` (Windows)

The Rust project uses Cargo for dependency and build management.

`Cargo.lock` is committed to maintain reproducible dependency versions.

## 7. Testing and Validation

The Rust implementation is validated against the Python engine using:

`tests/test_rust_engine.py`

The test verifies that both implementations produce byte-identical JSON output for the same input.

This ensures compatibility between the Rust accelerator and the Python implementation.

## 8. Performance

Rust is used to reduce the processing time of large folded stack datasets.

The standalone architecture avoids Python ABI coupling.

Performance is evaluated by comparing Rust and Python processing times using identical input data.

## 9. Current Implementation Status

| Feature | Status |
|---|---|
| Tree generation | Implemented – T0.7 |
| Version command | Implemented – T0.7 |
| Python fallback | Supported |
| Differential processing | Planned – T3.4 |

The Rust accelerator currently focuses on reliable and efficient folded-stack tree generation.
