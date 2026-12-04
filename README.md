# RunLens

RunLens helps you find out why a Claude Code run stopped and compare usage across many runs. It reads saved `stream-json` logs on your machine and reports outcomes, timing, token usage, and account or capacity signals.

![RunLens terminal output showing a five-hour limit on a synthetic Claude Code run](docs/images/runlens-terminal.png)

## Quick start

Use Python 3.11 or later. Run these commands from the repository root.

```sh
git clone https://github.com/hlven/runlens.git
cd runlens
python -m runlens summarize examples/session-limit.jsonl
```

Both files in `examples/` are synthetic. To compare them, import them into a local SQLite database and run a report.

```sh
python -m runlens import --db demo.sqlite3 examples/success.jsonl examples/session-limit.jsonl
python -m runlens report --db demo.sqlite3
python -m runlens report --db demo.sqlite3 --format csv --output demo-report.csv
```

## What you can do

| Command | Use it to |
| --- | --- |
| `summarize` | Inspect one log, including incomplete runs, five-hour limits, weekly limits, and ambiguous API errors. |
| `import` | Index multiple logs locally. Importing identical file contents again leaves the index unchanged. |
| `list` | Filter indexed runs by status or model. |
| `report` | Compare runs by model and status in text, JSON, or CSV, with duration percentiles and token totals. |

To capture your own log from Claude Code, use `--output-format stream-json --verbose`.

```sh
claude -p "Summarize this project" --output-format stream-json --verbose > run.jsonl
python -m runlens summarize run.jsonl --format json
```

RunLens uses Python's standard library. The SQLite index stores run metadata and counters. Reports expose grouped metrics such as durations and token counts. See the [CLI reference](docs/reference.md) for exit codes, what gets stored, and how usage estimates work.

## Tests

```sh
python -m unittest discover -s tests -v
```

Released under the [MIT License](LICENSE).
