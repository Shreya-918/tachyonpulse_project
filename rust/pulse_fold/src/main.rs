//! `pulse_fold` — standalone Rust accelerator for TachyonPulse.
//!
//! A sidecar binary, not a Python extension (ADR-005). Python calls it with
//! `subprocess`; `PULSE_RUST=0` makes the engine use its Python implementation.
//!
//! Contract: C2 folded lines in, C3 flamegraph tree out (`docs/contracts.md`).
//!
//! ```text
//! pulse_fold tree   < folded.txt  > tree.json
//! pulse_fold --version
//! ```

use std::collections::BTreeMap;
use std::io::{self, BufRead, Write};

use serde::Serialize;

/// One node of the folded tree while it is being built.
#[derive(Default)]
struct Node {
    /// Samples that include this node (self + descendants).
    value: u64,
    children: BTreeMap<String, Node>,
}

impl Node {
    fn insert(&mut self, frames: &[&str], count: u64) {
        self.value += count;
        if let Some((first, rest)) = frames.split_first() {
            self.children
                .entry((*first).to_string())
                .or_default()
                .insert(rest, count);
        }
    }

    /// Consume the tree into the C3 shape, sorting children by `value` desc.
    fn into_json(self, name: String) -> OutNode {
        let mut children: Vec<OutNode> = self
            .children
            .into_iter()
            .map(|(child_name, child)| child.into_json(child_name))
            .collect();
        children.sort_by(|a, b| b.value.cmp(&a.value).then_with(|| a.name.cmp(&b.name)));
        OutNode {
            name,
            value: self.value,
            children,
        }
    }
}

/// C3 output node. Field order is the wire format: `name`, `value`, `children`.
#[derive(Serialize)]
struct OutNode {
    name: String,
    value: u64,
    children: Vec<OutNode>,
}

/// Read folded lines (C2) from `reader`, write one C3 JSON document to `writer`.
///
/// Nothing is written until every line has parsed, so a bad input never produces
/// a half-written tree.
fn run_tree<R: BufRead, W: Write>(reader: R, writer: &mut W) -> Result<u64, String> {
    let mut root = Node::default();

    for (index, line) in reader.lines().enumerate() {
        let lineno = index + 1;
        let line = line.map_err(|error| format!("line {lineno}: cannot read input: {error}"))?;
        if line.trim().is_empty() {
            continue;
        }

        // C2 rule 2: the count is separated by the *last* space.
        let (stack, count) = line
            .rsplit_once(' ')
            .ok_or_else(|| format!("line {lineno}: missing count, expected '<stack> <count>'"))?;
        let count: u64 = count
            .parse()
            .map_err(|_| format!("line {lineno}: count is not a positive integer: {count:?}"))?;
        if count == 0 {
            return Err(format!("line {lineno}: count must be positive"));
        }

        let frames: Vec<&str> = stack.split(';').collect();
        if frames.iter().any(|frame| frame.is_empty()) {
            return Err(format!("line {lineno}: empty frame in {stack:?}"));
        }

        root.insert(&frames, count);
    }

    let total = root.value;
    let tree = root.into_json("root".to_string());
    let json =
        serde_json::to_string(&tree).map_err(|error| format!("cannot encode json: {error}"))?;
    writeln!(writer, "{json}").map_err(|error| format!("cannot write output: {error}"))?;
    Ok(total)
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();

    let result = match args.first().map(String::as_str) {
        Some("tree") => {
            let stdin = io::stdin();
            let stdout = io::stdout();
            let mut out = io::BufWriter::new(stdout.lock());
            run_tree(stdin.lock(), &mut out).and_then(|_| {
                out.flush()
                    .map_err(|error| format!("cannot flush output: {error}"))
            })
        }
        Some("--version" | "-V") => {
            println!("pulse_fold {}", env!("CARGO_PKG_VERSION"));
            Ok(())
        }
        Some(other) => Err(format!(
            "unknown command {other:?} (expected 'tree' or '--version')"
        )),
        None => Err("usage: pulse_fold tree < folded.txt > tree.json".to_string()),
    };

    if let Err(message) = result {
        eprintln!("pulse_fold: {message}");
        std::process::exit(2);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tree(input: &str) -> Result<String, String> {
        let mut out = Vec::new();
        run_tree(io::Cursor::new(input), &mut out)?;
        Ok(String::from_utf8(out).expect("output is utf-8"))
    }

    #[test]
    fn builds_a_sorted_tree() {
        let json = tree("a;b 3\na;c 5\n").expect("valid input");
        assert_eq!(
            json.trim(),
            r#"{"name":"root","value":8,"children":[{"name":"a","value":8,"children":[{"name":"c","value":5,"children":[]},{"name":"b","value":3,"children":[]}]}]}"#
        );
    }

    #[test]
    fn skips_blank_lines_and_handles_crlf() {
        let json = tree("\n  \r\na 1\r\n").expect("valid input");
        assert_eq!(
            json.trim(),
            r#"{"name":"root","value":1,"children":[{"name":"a","value":1,"children":[]}]}"#
        );
    }

    #[test]
    fn rejects_a_bad_count() {
        let error = tree("a;b nope\n").expect_err("bad count must fail");
        assert!(error.contains("count"), "{error}");
    }

    #[test]
    fn rejects_an_empty_frame() {
        assert!(tree("a;;b 1\n").is_err());
    }
}
