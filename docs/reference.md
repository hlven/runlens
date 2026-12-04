# CLI reference

RunLens is a local command-line tool for analyzing completed Claude Code `--output-format stream-json`
logs. It needs Python 3.11+ and uses only the standard library. It has no build step and makes no
network access.

```
python -m runlens summarize LOG [--format text|json] [--max-line-bytes N] [--output PATH]
python -m runlens import --db PATH LOG [LOG ...] [--max-line-bytes N]
python -m runlens list --db PATH [--status success|error|incomplete] [--model SUBSTR] [--limit N] [--format text|json] [--output PATH]
python -m runlens report --db PATH [--status success|error|incomplete] [--model SUBSTR] [--format text|json|csv] [--output PATH]
```

`LOG` can be `-` to read stdin. `import` accepts `-` at most once. It expands quoted path patterns such as `"logs/*.jsonl"` in sorted order. An existing literal path takes precedence. Unmatched patterns give exit code 4, and the batch continues. `python -m runlens COMMAND --help` shows the options and examples.

```
python -m runlens summarize run.jsonl
claude -p "task" --output-format stream-json --verbose | python -m runlens summarize - --format json
python -m runlens import --db runs.sqlite3 logs/a.jsonl logs/b.jsonl
python -m runlens list --db runs.sqlite3 --status error --model opus --limit 10 --format json
python -m runlens report --db runs.sqlite3 --format csv --output nightly.csv
```

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success. This includes partial logs (truncated, malformed lines, or no result); `issues` describes what was wrong. |
| 1 | Internal error (a bug; Python prints a traceback). |
| 2 | Usage error: bad argument or option value (including a number above 2⁶³−1, a `--model` with undecodable bytes, or a `--db` that is empty or `:memory:`), missing command, or `-` given twice. |
| 3 | Invalid input: the file is empty or has no recognized stream-json record (for example, all lines are invalid JSON or of unknown types). |
| 4 | An input file cannot be read or the output cannot be written. Output failures report `output closed` or `cannot write output`. |
| 5 | Database error: the database cannot be opened or written, is locked, is not a RunLens database, has a newer schema version, or (for `list` and `report`) does not exist or has no RunLens schema (for example, an empty file; `list` and `report` never create one). |
| 130 | Interrupted (Ctrl-C). Any open import transaction is rolled back. |

`import` processes each file in its own transaction and keeps going after input errors with exit codes 3 and 4. It then returns the worst code it hit, where 4 ranks above 3, which ranks above 0. A database error (5) or an output error (4) stops the command immediately; files already imported stay committed. A missing or broken stderr never changes the exit code.

## Output

`summarize`, `list` and `report` accept `-o PATH` or `--output PATH` to write UTF-8 bytes directly to a file. An existing output file is replaced only after the new write succeeds. Pick a destination different from the input log or database. Use this option in scripts that run under PowerShell versions before 7.4, where shell redirection can change the file encoding. The default destination is stdout, also selected by `--output -`.

* **Text output** is short. It escapes control and bidi characters so that log content cannot drive the terminal.
* **JSON output** (`runlens.summary.v1`, `runlens.list.v1`, `runlens.report.v1`) is UTF-8 whatever the console code page. Keys are always present (`null` when unknown) and in a fixed order. Lists are in a fixed order, and the same input gives byte-identical output.
* **Times** are UTC and use `YYYY-MM-DDTHH:MM:SSZ`. (The database keeps `imported_at` with milliseconds; `list` reports it to the second.)

## How a log is interpreted

**Run identity.** A run is identified by the SHA-256 of its raw input bytes, computed incrementally while the file is read. Importing a renamed copy or the same file twice reports `unchanged` and displays the stored outcome. Files that differ by even one byte are separate runs, even when they share a `session_id`. Import completed logs to avoid counting multiple snapshots of a growing file. Re-importing identical bytes with different settings or a newer RunLens preserves the original analysis. `list` shows the `parser_version` stored for each run. To refresh a batch under the current parser, import the original logs into a new index.

**Reading.** RunLens reads the input as JSON Lines in 64 KiB chunks and holds at most one line in memory.
* It accepts LF and CRLF line endings, a UTF-8 BOM, and UTF-16 with a BOM (written by Windows PowerShell 5.1 `>`).
* A line longer than `--max-line-bytes` (default 8 MiB, not counting the line ending, so LF and CRLF copies behave the same) is skipped and recorded as `oversize_line`. The issue is `info` for `user` lines, which hold tool output, and `warn` otherwise.
* Damaged character data is replaced with U+FFFD. `invalid_utf8` records malformed bytes in the UTF-8 parsing stream, including replacement markers from damaged UTF-16 input. A partial UTF-16 unit at EOF is recorded as `truncated_tail` and discarded, so a complete final JSON record can still be read.
* Other problems produce typed issues with the first line number: invalid JSON, NaN/Infinity, non-objects, objects without a `type`, unknown `type` values, blank lines, a missing final newline and a truncated tail.
* Unknown types and unknown keys are ignored. This keeps newer logs readable.

**Invocation boundaries.** One file may contain several invocations, for example concatenated logs or a streaming-input session that emits one `result` per turn. RunLens splits the file into *attempts*:
1. `system/init` starts a new attempt. Any substantive attempt still open becomes `incomplete`. Hook and similar lines immediately before an init are folded into the new attempt when they have the same or no `session_id` and form the start of the file or of a new session.
2. `result` ends the current attempt.
3. An event that arrives after a `result` starts a `continuation` attempt. It inherits the init metadata only if its session (or, when it has no `session_id`, the most recent session) matches the last init's session.
4. If the trailing lines have no assistant, user, result or stream content, they are merged into the previous attempt instead (for example, a `rate_limit_event` after the result). Signals from these lines are listed, but they are never terminal, because an event after the result cannot explain it.
5. A change of `session_id` without an init starts a `session_change` attempt.
6. A line with the same `uuid` and the same bytes as an earlier line is dropped as `duplicate_line`. The same `uuid` with different bytes is kept and reported as `uuid_conflict`.

Every attempt is analyzed. Run-level `status` and `cause` are those of the **last** attempt. Usage and cost totals add up every attempt.

**Outcome.**
* `success` requires a result with `subtype == "success"` and `is_error == false`, and no terminal failure in a synthetic API message. If the CLI reported success but a synthetic API error ended the attempt, the outcome is `error` and `cli_reported` keeps `success`.
* `error` covers every other attempt that has a result.
* `incomplete` means there is no result.

**Cause.** The cause comes from a terminal blocking signal, ranked account limit, then ambiguous rate limit, then capacity, then other API error. Without such a signal it comes from the result subtype (`max_turns`, `max_budget`, `execution_error`, `other_result_error`). An attempt with no result is `truncated` if its last line was bad and `interrupted` otherwise. Anything else is `unknown`.

**Signals and provenance.** Only text that the CLI generated is ever classified:
* **Tier A** uses structured fields. A1 reads `rate_limit_event.rate_limit_info` and maps `status` as follows: `rejected` becomes `rejected`, `allowed_warning` becomes `warning`, `allowed` stays `allowed`, and any other value gives an issue and no signal. A2 reads the `error` field of a synthetic assistant message, which is one with model `<synthetic>`, `isApiErrorMessage: true`, or a string `error`.
* **Tier B** uses anchored patterns on the text of a synthetic message, such as `Claude AI usage limit reached|<epoch>`, `5-hour limit reached`, `Weekly limit reached`, `Opus weekly limit reached` and `API Error: 529 …`.
* **Tier C** applies the same patterns to `result.result`, but only when `is_error` is true, the text is at most 300 characters, it differs from the last model text, and no terminal signal already explains the failure.

Model output, tool inputs and results, user prompts, stream events and non-JSON lines such as stderr are never pattern-matched, even if they contain these exact strings. RunLens never concludes that an account is limited from model output.

`rateLimitType` maps to signal classes like this:

| `rateLimitType` | Class |
|---|---|
| `five_hour` | `five_hour` |
| `seven_day` | `weekly_general` |
| `seven_day_<x>` | `weekly_model` with `scope` set to `x`, e.g. `seven_day_opus` → `opus`, `seven_day_sonnet` → `sonnet`, `seven_day_fable` → `fable` |
| `overage` | `overage` |
| missing or unknown | `account_unspecified`, with `raw_type` kept |

* `resetsAt` may be epoch seconds, epoch milliseconds, or ISO 8601 with a timezone. It is reported as UTC. Values outside 2001-2100, and naive timestamps, become `null`.
* A signal is *terminal* if no model output follows it in the attempt and it arrived no later than the attempt's result. `allowed` and `warning` signals never explain a failure.
* `raw_type` is kept only when it is a type token (`^[A-Za-z0-9_.-]{1,64}$`, for example `rate_limit` or `seven_day_opus`). Free text in an `error` field or `rateLimitType` gives `raw_type: null` and a `field_invalid` issue; free text in an `API Error` body's `error.type` gives `raw_type: null`.

**Usage.** RunLens takes token usage from the terminal `result` line and counts each attempt once:
* It uses `modelUsage`, summed over the models, when present (`result_model_usage`). Otherwise it uses `usage` (`result_usage`). Per-message `assistant` usage is never added on top.
* Model names are cleaned (lone surrogates become U+FFFD; names over 128 characters are truncated with `…`). Distinct `modelUsage` keys that clean to the same name are merged into one row (counters and cost added, saturating) and reported as `field_invalid`.
* An attempt without result usage can get a labelled estimate, `message_max_estimate`. This takes the maximum of each counter over a message's repeated lines, then sums the messages, leaving out synthetic messages.
* Cost comes from `total_cost_usd`, then `total_cost`, then `cost_usd`. The key used is recorded, and the value is a client-side estimate.
* Run totals saturate instead of overflowing: token counters at 2⁶³−1 and cost at the largest finite double, so JSON output stays valid.

## What is stored (privacy)

`import` writes only aggregate metadata. Each write is one `BEGIN IMMEDIATE` transaction with parameterized SQL.

* **run:** SHA-256, byte and line counts, encoding, parser version, import time, final status and cause, attempt count, first session ID, token totals, cost, and issue counts.
* **run_model:** the model names seen.
* **attempt:** split reason, line range, session ID, CLI version, init model, permission mode, outcome, cause, result subtype, durations, turn count, cost, token usage, and counters (assistant, synthetic and tool messages, tool errors, subagent lines, permission denials).
* **attempt_model_usage:** per-model token usage.
* **signal:** class, scope, status, tier, rule, terminal flag, count, line range, reset time (UTC), utilization, overage flag, HTTP status, and the CLI's error-type token.
* **issue:** kind, severity, count and first line.

RunLens **never** stores source paths or filenames, `cwd`, prompts, model text, tool inputs or outputs, result text, synthetic or diagnostic message text, or reset wording such as "resets 3pm". The reset wording appears only in `summarize` output. Model text exists in memory only long enough to be hashed.

**Schema.** The database records its schema version in `PRAGMA user_version = 1` and in `meta.schema_version`. A database with a newer version, or an unversioned database that already contains other tables, is refused with exit code 5. The DDL is in `runlens/store.py`. `list` returns the newest import first (descending `run_id`) with a default `--limit` of 50. `--status` matches the run's final status, and `--model` is a case-insensitive substring match against any model the run used (an empty `--model ""` therefore matches every run that recorded at least one model).

## Batch report

`report` aggregates the imported runs, for example to compare an overnight batch. It reads schema v1 as is (no migration), never writes to the database, and runs all of its queries in one read transaction, so a concurrent import cannot make the numbers disagree. Aggregation happens in SQLite; memory grows only with the number of output groups.

**Unit and grouping.** The unit is an imported run (one distinct log). Runs are grouped by:
* **models**: the run's set of model names, exactly the `models` that `list` shows (init model, assistant models and `modelUsage` keys; never `<synthetic>`), sorted by code point. A run that used several models forms its own group, so `[claude-haiku-4-5, claude-opus-4-5]` and `[claude-opus-4-5]` are separate groups. A run with no recorded model has the empty set.
* **status**: the run's final status (`success`, `error`, `incomplete`), as in `list`.

Runs that share a `session_id` are still separate runs; re-importing identical bytes adds nothing. Groups are ordered by model set (UTF-8 byte order of the sorted names), then `success`, `error`, `incomplete`. The order and every value depend only on the stored runs, not on import order.

**Filters.** `--status` and `--model` use the same SQL as `list` and select the same runs; `report` has no `--limit` because it aggregates everything selected.

**Fields** (per group, and in `total` for all selected runs):

| Field | Meaning |
|---|---|
| `runs` | Number of runs. |
| `completed` / `incomplete` | Runs whose final attempt has a `result` line (`success` or `error`) / has none. |
| `attempts` | Sum of the runs' attempt counts, including attempts beyond the 1,000 that are stored. |
| `duration_ms.count` | Runs with a known duration. A run's duration is the sum of `result.duration_ms` over all its attempts; it is unknown if any attempt has no `duration_ms` (for example an interrupted attempt) or if attempts were omitted from storage, because a partial sum would understate the run. |
| `duration_ms.median`, `duration_ms.p95` | Nearest-rank percentiles of the known durations: with the `n` known values sorted ascending, pXX is the ⌈XX/100 × n⌉-th value. The median is p50, so it is the lower middle value when `n` is even. Values are never interpolated, so each one is an observed run duration. `null` when `count` is 0. |
| `tokens.input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens` | Sums of the runs' stored token totals. A counter is `null` only when no run in the group has it, and a run without it adds nothing (it is not treated as 0). Sums saturate at 2⁶³−1. |
| `tokens.runs_by_basis` | Run counts by the source of their totals. `result` uses result counters, `estimate` uses message counters when result usage is missing, `mixed` uses both within one run, and `none` indicates missing usage evidence. |
| `tokens.basis` | `result` or `estimate` when every run with usage has that basis, `mixed` otherwise, `null` when no run has usage. |
| `tokens.runs_cumulative_usage_possible` | Runs flagged `cumulative_usage_possible`, whose totals may overcount (see Limitations). They are summed as stored, never corrected. |

Duration and token counters that are not non-negative integers in the database (which `import` never writes) count as unknown.

**Formats.**
* `json` (`runlens.report.v1`): `{schema, filters: {status, model}, total, groups: [...]}`. Each group is `{models, status, runs, completed, incomplete, attempts, duration_ms: {count, median, p95}, tokens: {basis, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, runs_by_basis: {result, estimate, mixed, none}, runs_cumulative_usage_possible}}`; `total` has the same keys with `models` and `status` set to `null`. Model names are exact.
* `csv`: RFC 4180 with CRLF row endings; fields that contain a comma, a quote or a line break are quoted, and quotes are doubled. UTF-8 without a BOM. The header is followed by one `group` row per group, then one `total` row. Columns: `row, models, model_count, status, runs, completed, incomplete, attempts, duration_count, duration_median_ms, duration_p95_ms, tokens_basis, usage_runs_result, usage_runs_estimate, usage_runs_mixed, usage_runs_none, cumulative_usage_runs, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens`. An unknown value is an empty cell; zero is `0`. `models` joins the names with ` + ` (use JSON when a name may itself contain ` + `). **Formula injection:** a text cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return is prefixed with `'`, so `-x` is written `'-x`; other text and all numeric cells are written unchanged.
* `text`: one `all` line, then one line per group. Control and bidi characters are escaped. It is meant for reading, not parsing.

**What a report contains.** Only model names, statuses, counts, durations and token totals. It never contains run digests, session IDs, paths (of logs or of the database), `cwd`, prompts, model or tool text, result text, synthetic or diagnostic messages, stderr lines or signal details.

```
python -m runlens import --db nightly.sqlite3 "logs/*.jsonl"
python -m runlens report --db nightly.sqlite3
python -m runlens report --db nightly.sqlite3 --status success --model opus --format json
python -m runlens report --db nightly.sqlite3 --format csv --output nightly.csv
```

Example text output:

```
all            6 run(s)  completed 5  incomplete 1  attempts 6  duration n=4 median 12.0s p95 30.0s  tokens in 119 out 232 cache r 345 w 458 (mixed; 1 run(s) without usage)
success        1 run(s)  completed 1  incomplete 0  attempts 1  duration n=1 median 20.0s p95 20.0s  tokens in 6 out 7 cache r 8 w 9 (result)  claude-haiku-4-5 + claude-opus-4-5
success        2 run(s)  completed 2  incomplete 0  attempts 2  duration n=2 median 12.0s p95 30.0s  tokens in 101 out 202 cache r 303 w 404 (result)  claude-opus-4-5
error          1 run(s)  completed 1  incomplete 0  attempts 1  duration n=1 median 5.0s p95 5.0s  tokens in 10 out 20 cache r 30 w 40 (result)  claude-opus-4-5
success        1 run(s)  completed 1  incomplete 0  attempts 1  duration n=0  tokens n/a  claude-sonnet-4-5
incomplete     1 run(s)  completed 0  incomplete 1  attempts 1  duration n=0  tokens in 2 out 3 cache r 4 w 5 (estimate)  claude-sonnet-4-5
```

## Limitations

* Field names and message patterns come from observed CLI output. They are not a published contract.
* Stream-json has no timestamps, so durations come only from `result.duration_ms`.
* Memory use is bounded by caps that are reported when exceeded:
  * 1,000 attempts are listed per run; any beyond that count in the totals but are not listed or stored (`attempts_omitted`).
  * 64 signal groups per attempt (`signal_overflow`).
  * Up to 32 named models. Excess `modelUsage` counters roll into an aggregate row, and the log is flagged with `model_overflow`.
  * Duplicate-line detection remembers the most recent 10,000 UUIDs. `dedup_window_exceeded` marks inputs that exceed that history.
* Streaming-input sessions can report cumulative usage in each `result`, so the run totals can overcount those sessions. Each `continuation` attempt that inherited same-session init metadata and has a result with cost or usage is flagged with a `cumulative_usage_possible` (warn) issue. RunLens still adds every attempt as documented and does not try to compute deltas, because whether these values are per-turn or running totals has not been confirmed against captured logs.
* The estimate assumes that a message's repeated lines are contiguous.
* 429 errors with no window evidence stay `rate_limit_unspecified`. RunLens doesn't guess, and a limit can be caused by other sessions on the same account.
* `report` durations come only from `result.duration_ms`. Whether streaming-input sessions report it per turn or cumulatively is unconfirmed, like their usage.

## Tests

```
python -m unittest discover -s tests -v
```

Run this from the project root. The tests create temporary files only under `tests/tmp_runlens_*` and delete them afterwards (on Windows, a file that is still locked can leave a directory behind).
