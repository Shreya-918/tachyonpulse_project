# Third-party assets

The static HTML report (`pulse/engine/report.py`) inlines two unmodified JavaScript/CSS
libraries so the generated file opens offline with no runtime dependency on Python's
standard library directory.

| Asset | Version | License | Upstream | Vendored copy |
|---|---|---|---|---|
| D3 | 7.8.5 | ISC | https://github.com/d3/d3 | `pulse/engine/vendor/d3.min.js` |
| d3-flame-graph | 4.1.3 | Apache-2.0 | https://github.com/spiermar/d3-flame-graph | `pulse/engine/vendor/d3-flamegraph.min.js`, `d3-flamegraph.css` |

Source of the copies: Python 3.15.2 standard library
`Lib/profiling/sampling/_vendor/` (`d3/7.8.5/` and `d3-flame-graph/4.1.3/`).
The full license texts are kept next to the assets:

- `pulse/engine/vendor/LICENSE-d3.txt`
- `pulse/engine/vendor/LICENSE-d3-flame-graph.txt`

`d3-flame-graph` is Apache-2.0; its license text is retained verbatim in the vendor
directory. Neither library is modified by TachyonPulse.
