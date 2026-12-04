"""`report`: aggregate summaries of an imported batch (runlens.report.v1, CSV, text)."""
import csv
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import types
import unittest
from unittest import mock

from logkit import (PROJECT_DIR, analyze, assistant, init, jsonl, result, synthetic, tempdir, tool_result,
                    usage, write)
from runlens.cli import main
from runlens.render import REPORT_CSV_COLUMNS, csv_cell
from runlens.store import SCHEMA_VERSION, Store

OPUS, SONNET, HAIKU = "claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5"
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
INT_MAX = 2**63 - 1


def run_cli(*argv, stdin=b""):
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    fake_stdin = types.SimpleNamespace(buffer=io.BytesIO(stdin))
    with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err), \
            mock.patch.object(sys, "stdin", fake_stdin):
        code = main(list(argv))
        out.flush()
        err.flush()
    return code, out.buffer.getvalue().decode("utf-8"), err.buffer.getvalue().decode("utf-8")


def res(tag, session, *, duration=12000, tokens=(100, 200, 300, 400), **kw):
    """A result line; ``duration=None`` / ``tokens=None`` leave the field out entirely."""
    obj = result(uuid=f"r-{tag}", text=f"done {tag}", session=session,
                 usage=None if tokens is None else usage(*tokens), **kw)
    if duration is None:
        del obj["duration_ms"]
    else:
        obj["duration_ms"] = duration
    return obj


def run_log(tag, model, *tail, session="night-1", asst_usage=None):
    return jsonl(init(session=session, model=model, uuid=f"i-{tag}"),
                 assistant(f"work {tag}", model=model, session=session, usage=asst_usage), *tail)


MIXED_USAGE = {OPUS: {"inputTokens": 5, "outputTokens": 6, "cacheReadInputTokens": 7, "cacheCreationInputTokens": 8},
               HAIKU: {"inputTokens": 1, "outputTokens": 1, "cacheReadInputTokens": 1, "cacheCreationInputTokens": 1}}

# An ordinary overnight batch: a and b share a session; d used two models; e was killed
# (no result, estimated usage); f finished but reported neither duration nor usage.
BATCH = {
    "a": run_log("a", OPUS, res("a", "night-1", duration=12000)),
    "b": run_log("b", OPUS, res("b", "night-1", duration=30000, tokens=(1, 2, 3, 4))),
    "c": run_log("c", OPUS, res("c", "night-2", duration=5000, tokens=(10, 20, 30, 40),
                                subtype="error_max_turns", is_error=True), session="night-2"),
    "d": run_log("d", OPUS, res("d", "night-3", duration=20000, tokens=None, model_usage=MIXED_USAGE),
                 session="night-3"),
    "e": run_log("e", SONNET, session="night-4", asst_usage=usage(2, 3, 4, 5)),
    "f": run_log("f", SONNET, res("f", "night-5", duration=None, tokens=None, cost=None), session="night-5"),
}


def brief(g):
    d, t = g["duration_ms"], g["tokens"]
    return (g["models"], g["status"], g["runs"], g["completed"], g["incomplete"], g["attempts"],
            (d["count"], d["median"], d["p95"]), t["basis"], tuple(t[k] for k in TOKENS),
            tuple(t["runs_by_basis"][k] for k in ("result", "estimate", "mixed", "none")))


EXPECTED_GROUPS = [
    ([HAIKU, OPUS], "success", 1, 1, 0, 1, (1, 20000, 20000), "result", (6, 7, 8, 9), (1, 0, 0, 0)),
    ([OPUS], "success", 2, 2, 0, 2, (2, 12000, 30000), "result", (101, 202, 303, 404), (2, 0, 0, 0)),
    ([OPUS], "error", 1, 1, 0, 1, (1, 5000, 5000), "result", (10, 20, 30, 40), (1, 0, 0, 0)),
    ([SONNET], "success", 1, 1, 0, 1, (0, None, None), None, (None,) * 4, (0, 0, 0, 1)),
    ([SONNET], "incomplete", 1, 0, 1, 1, (0, None, None), "estimate", (2, 3, 4, 5), (0, 1, 0, 0)),
]
# Durations known for a, b, c, d: sorted 5000, 12000, 20000, 30000.
# Nearest rank: median = ceil(0.5*4) = 2nd -> 12000; p95 = ceil(0.95*4) = 4th -> 30000.
EXPECTED_TOTAL = (None, None, 6, 5, 1, 6, (4, 12000, 30000), "mixed", (119, 232, 345, 458), (4, 1, 0, 1))


class ReportBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempdir()
        self.dir = self._tmp.name
        self.db = os.path.join(self.dir, "runs.sqlite3")
        self.store = Store.open(self.db)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def load(self, *logs, store=None):
        for data in logs:
            (store or self.store).add_run(analyze(data))


class ReportAggregation(ReportBase):
    def test_hooks_before_concatenated_runs_preserve_duration(self):
        def hook(session):
            return {"type": "system", "subtype": "hook_response", "session_id": session}

        data = jsonl(hook("one"), init(session="one", uuid="i-one"), res("one", "one", duration=1000),
                     hook("two"), init(session="two", uuid="i-two"), res("two", "two", duration=2000))
        self.load(data)
        total = self.store.report()["total"]
        self.assertEqual(total["attempts"], 2)
        self.assertEqual(total["duration_ms"], {"count": 1, "median": 3000, "p95": 3000})

    def test_groups_counts_durations_and_tokens(self):
        self.load(*BATCH.values())
        rep = self.store.report()
        self.assertEqual(rep["schema"], "runlens.report.v1")
        self.assertEqual(list(rep), ["schema", "filters", "total", "groups"])
        self.assertEqual(rep["filters"], {"status": None, "model": None})
        self.assertEqual([brief(g) for g in rep["groups"]], EXPECTED_GROUPS)
        self.assertEqual(brief(rep["total"]), EXPECTED_TOTAL)
        self.assertEqual(list(rep["groups"][0]), ["models", "status", "runs", "completed", "incomplete",
                                                  "attempts", "duration_ms", "tokens"])
        self.assertEqual(list(rep["total"]["tokens"]), ["basis", *TOKENS, "runs_by_basis",
                                                        "runs_cumulative_usage_possible"])

    def test_runs_sharing_a_session_stay_separate_and_reimport_adds_nothing(self):
        self.load(BATCH["a"], BATCH["b"], BATCH["a"])  # the second "a" is the same bytes: unchanged
        rep = self.store.report()
        self.assertEqual([(g["models"], g["status"], g["runs"]) for g in rep["groups"]], [([OPUS], "success", 2)])
        self.assertEqual(rep["total"]["tokens"]["input_tokens"], 101)

    def test_all_missing_metrics_stay_unknown(self):
        rep = self.store.report()  # schema present, no runs
        self.assertEqual(rep["groups"], [])
        self.assertEqual(brief(rep["total"]),
                         (None, None, 0, 0, 0, 0, (0, None, None), None, (None,) * 4, (0, 0, 0, 0)))
        self.load(BATCH["f"])  # finished, but without duration_ms or usage
        g = self.store.report()["groups"][0]
        self.assertEqual(g["duration_ms"], {"count": 0, "median": None, "p95": None})
        self.assertEqual([g["tokens"][k] for k in ("basis", *TOKENS)], [None] * 5)
        self.assertEqual((g["runs"], g["completed"]), (1, 1))

    def test_partial_counters_sum_only_known_values(self):
        only_input = result(uuid="r-p", session="s-p")
        only_input["usage"] = {"input_tokens": 9}
        self.load(run_log("p", OPUS, only_input, session="s-p"), BATCH["a"])
        t = self.store.report()["total"]["tokens"]
        self.assertEqual([t[k] for k in TOKENS], [109, 200, 300, 400])  # unknown counters are not zero

    def test_run_duration_sums_attempts_and_is_unknown_if_any_is_missing(self):
        both = jsonl(init(model=OPUS, uuid="i-g1", session="s-g"), assistant(model=OPUS, session="s-g"),
                     res("g1", "s-g", duration=1000),
                     init(model=OPUS, uuid="i-g2", session="s-g"), assistant(model=OPUS, session="s-g"),
                     res("g2", "s-g", duration=2500))
        killed_first = jsonl(init(model=OPUS, uuid="i-h1", session="s-h"), assistant(model=OPUS, session="s-h"),
                             init(model=OPUS, uuid="i-h2", session="s-h"), assistant(model=OPUS, session="s-h"),
                             res("h", "s-h", duration=4000))
        self.load(both, killed_first)
        [g] = self.store.report()["groups"]
        self.assertEqual((g["runs"], g["attempts"]), (2, 4))
        self.assertEqual(g["duration_ms"], {"count": 1, "median": 3500, "p95": 3500})

    def test_nearest_rank_percentiles(self):
        logs = [run_log(f"n{i}", OPUS, res(f"n{i}", f"s{i}", duration=1000 * i), session=f"s{i}")
                for i in range(1, 21)]
        self.load(*logs[:3])
        self.assertEqual(self.store.report()["total"]["duration_ms"], {"count": 3, "median": 2000, "p95": 3000})
        self.load(logs[3])  # even count: the lower middle value, never an interpolated one
        self.assertEqual(self.store.report()["total"]["duration_ms"], {"count": 4, "median": 2000, "p95": 4000})
        self.load(*logs[4:])  # n = 20: p95 is the 19th smallest
        self.assertEqual(self.store.report()["total"]["duration_ms"], {"count": 20, "median": 10000, "p95": 19000})

    def test_sums_are_exact_and_saturate_instead_of_failing(self):
        big = run_log("x1", OPUS, res("x1", "s-x1", tokens=(INT_MAX, INT_MAX, 0, 1)), session="s-x1")
        big2 = run_log("x2", OPUS, res("x2", "s-x2", tokens=(INT_MAX, 1, 0, 1)), session="s-x2")
        long_run = jsonl(init(model=OPUS, uuid="i-x3", session="s-x3"),
                         res("x3a", "s-x3", duration=INT_MAX, tokens=None),
                         init(model=OPUS, uuid="i-x4", session="s-x3"),
                         res("x3b", "s-x3", duration=INT_MAX, tokens=None))
        exact = [run_log(f"y{i}", SONNET, res(f"y{i}", f"s-y{i}", duration=2**40 + i, tokens=(2**40 + 3, 2**33 + 5, 0, 0)),
                         session=f"s-y{i}") for i in (1, 2)]
        self.load(big, big2, long_run, *exact)
        groups = {(tuple(g["models"]), g["status"]): g for g in self.store.report()["groups"]}
        t = groups[(OPUS,), "success"]["tokens"]
        self.assertEqual([t[k] for k in TOKENS], [INT_MAX, INT_MAX, 0, 2])
        self.assertEqual(groups[(OPUS,), "success"]["duration_ms"]["p95"], INT_MAX)
        t = groups[(SONNET,), "success"]["tokens"]
        self.assertEqual([t["input_tokens"], t["output_tokens"]], [2**41 + 6, 2**34 + 10])
        self.assertEqual(groups[(SONNET,), "success"]["duration_ms"], {"count": 2, "median": 2**40 + 1, "p95": 2**40 + 2})

    def test_cumulative_usage_runs_are_counted(self):
        streaming = jsonl(init(session="s-c", model=OPUS), assistant(model=OPUS, session="s-c"),
                          res("c1", "s-c"), assistant(model=OPUS, session="s-c", msg_id="m2"), res("c2", "s-c"))
        self.load(streaming, BATCH["b"])
        t = self.store.report()["total"]["tokens"]
        self.assertEqual(t["runs_cumulative_usage_possible"], 1)
        self.assertEqual(t["input_tokens"], 201)  # summed as documented, flagged, never "corrected"


class ReportFilters(ReportBase):
    def test_filters_select_the_same_runs_as_list(self):
        self.load(*BATCH.values())
        cases = [(None, None), ("success", None), ("error", None), ("incomplete", None), (None, "OPUS"),
                 (None, "haiku"), ("success", "opus"), ("incomplete", "SONNET"), (None, ""),
                 (None, "gpt"), (None, "'; DROP TABLE run; --")]
        for status, model in cases:
            with self.subTest(status=status, model=model):
                rep = self.store.report(status=status, model=model)
                listed = self.store.list_runs(status=status, model=model, limit=INT_MAX)
                self.assertEqual(rep["total"]["runs"], len(listed))
                self.assertEqual(sum(g["runs"] for g in rep["groups"]), len(listed))
                self.assertEqual(rep["filters"], {"status": status, "model": model})
        self.assertEqual([(g["models"], g["status"]) for g in self.store.report(model="haiku")["groups"]],
                         [([HAIKU, OPUS], "success")])
        self.assertEqual([(g["models"], g["status"]) for g in self.store.report(status="success", model="OPUS")["groups"]],
                         [([HAIKU, OPUS], "success"), ([OPUS], "success")])
        self.assertEqual(self.store.report()["total"]["runs"], 6)  # the injection attempt dropped nothing

    def test_cli_filters_and_usage_errors(self):
        self.load(*BATCH.values())
        code, out, _ = run_cli("report", "--db", self.db, "--status", "error", "--model", "Opus", "--format", "json")
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["filters"], {"status": "error", "model": "Opus"})
        self.assertEqual([brief(g) for g in doc["groups"]], [EXPECTED_GROUPS[2]])
        for argv in (("--status", "weird"), ("--format", "xml"), ("--limit", "5"), ("--model", "bad\udcffname"),
                     ("--model",)):
            with self.subTest(argv=argv):
                self.assertEqual(run_cli("report", "--db", self.db, *argv)[0], 2)
        for name in ("", ":memory:"):
            self.assertEqual(run_cli("report", "--db", name)[0], 2)
        self.assertEqual(run_cli("report")[0], 2)  # --db is required
        self.assertEqual(run_cli("report", "--help")[0], 0)


class ReportDatabaseInputs(ReportBase):
    def test_missing_empty_and_foreign_databases(self):
        missing = os.path.join(self.dir, "missing.sqlite3")
        self.assertEqual(run_cli("report", "--db", missing)[0], 5)
        self.assertFalse(os.path.exists(missing))
        empty = write(self.dir, "empty.sqlite3", b"")
        code, _, err = run_cli("report", "--db", empty)
        self.assertEqual(code, 5)
        self.assertIn("not a RunLens database", err)
        self.assertEqual(os.path.getsize(empty), 0)  # report never writes a schema
        garbage = write(self.dir, "garbage.sqlite3", b"not sqlite" * 500)
        self.assertEqual(run_cli("report", "--db", garbage)[0], 5)
        newer = os.path.join(self.dir, "newer.sqlite3")
        con = sqlite3.connect(newer)
        con.execute("PRAGMA user_version = 99")
        con.close()
        self.assertEqual(run_cli("report", "--db", newer)[0], 5)

    def test_empty_index_in_every_format(self):
        code, out, _ = run_cli("report", "--db", self.db)
        self.assertEqual((code, out), (0, "no runs\n"))
        code, out, _ = run_cli("report", "--db", self.db, "--format", "json")
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual((doc["groups"], doc["total"]["runs"], doc["total"]["duration_ms"]["median"]), ([], 0, None))
        code, out, _ = run_cli("report", "--db", self.db, "--format", "csv")
        self.assertEqual(code, 0)
        rows = list(csv.reader(io.StringIO(out, newline="")))
        self.assertEqual(rows[0], list(REPORT_CSV_COLUMNS))
        total = dict(zip(rows[0], rows[1]))
        self.assertEqual(len(rows), 2)
        self.assertEqual((total["row"], total["runs"], total["duration_count"], total["duration_median_ms"],
                          total["input_tokens"], total["tokens_basis"]), ("total", "0", "0", "", "", ""))

    def test_preexisting_v1_rows_and_report_is_read_only(self):
        """Rows as an earlier v1 import (parser_version 1) or a hand edit could have left them.
        No migration is needed: the report reads schema v1 as is."""
        self.load(BATCH["a"])
        self.store.close()
        con = sqlite3.connect(self.db)

        def legacy(sha, durations, *, models=(), basis=None, tokens=(None,) * 4, omitted=0):
            rid = con.execute(
                "INSERT INTO run(sha256, byte_size, encoding, line_count, event_count, parser_version,"
                " imported_at, status, cause, attempt_count, attempts_omitted, session_id, multiple_sessions,"
                " usage_basis, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, cost_usd,"
                " issue_count, warn_count) VALUES (?,?,?,?,?,1,?,'success','none',?,?,NULL,0,?,?,?,?,?,NULL,0,0)",
                (sha * 64, 10, "utf-8", 1, 1, "2026-01-01T00:00:00.000Z", len(durations) + omitted, omitted,
                 basis, *tokens)).lastrowid
            for i, d in enumerate(durations, 1):
                con.execute("INSERT INTO attempt(run_id, ordinal, split_reason, missing_init, first_line,"
                            " last_line, outcome, cause, duration_ms, assistant_msgs, synthetic_msgs, tool_uses,"
                            " tool_errors, subagent_lines, truncated)"
                            " VALUES (?,?,'first_line',1,1,1,'success','none',?,0,0,0,0,0,0)", (rid, i, d))
            con.executemany("INSERT INTO run_model(run_id, model, model_fold) VALUES (?,?,?)",
                            [(rid, m, m.casefold()) for m in models])

        legacy("1", [None])  # no models, no usage, no duration
        legacy("2", ["abc"], models=("legacy-model",), basis="result", tokens=(-5, 7, None, None))  # malformed
        legacy("3", [1000], models=("legacy-model",), omitted=1)  # not every attempt stored
        con.commit()
        con.close()
        with open(self.db, "rb") as f:
            before = hashlib.sha256(f.read()).hexdigest()
        code, out, err = run_cli("report", "--db", self.db, "--format", "json")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual([brief(g) for g in doc["groups"]], [
            ([], "success", 1, 1, 0, 1, (0, None, None), None, (None,) * 4, (0, 0, 0, 1)),
            ([OPUS], "success", 1, 1, 0, 1, (1, 12000, 12000), "result", (100, 200, 300, 400), (1, 0, 0, 0)),
            (["legacy-model"], "success", 2, 2, 0, 3, (0, None, None), "result", (None, 7, None, None), (1, 0, 0, 1)),
        ])
        self.assertEqual(run_cli("report", "--db", self.db)[0], 0)
        self.assertIn("(no model)", run_cli("report", "--db", self.db)[1])
        with open(self.db, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), before)
        self.assertFalse(os.path.exists(self.db + "-journal") or os.path.exists(self.db + "-wal"))
        con = sqlite3.connect(self.db)
        try:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        finally:
            con.close()
        self.store = Store.open(self.db)


class ReportOutput(ReportBase):
    def test_deterministic_regardless_of_import_order(self):
        self.load(*BATCH.values())
        other_db = os.path.join(self.dir, "reversed.sqlite3")
        other = Store.open(other_db)
        try:
            self.load(*reversed(list(BATCH.values())), store=other)
        finally:
            other.close()
        for fmt in ("json", "csv", "text"):
            with self.subTest(fmt=fmt):
                first = run_cli("report", "--db", self.db, "--format", fmt)
                self.assertEqual(first[0], 0)
                self.assertEqual(first, run_cli("report", "--db", self.db, "--format", fmt))
                self.assertEqual(first, run_cli("report", "--db", other_db, "--format", fmt))

    def test_csv_quoting_newlines_formula_guard_and_non_ascii(self):
        names = ['=SUM(1,2) "q"\nline2', "+cmd", "-x", "@at", "\tTab", "\rret", "modèle-✓ 模型", OPUS,
                 "a=b, c"]
        self.load(*(run_log(f"m{i}", n, res(f"m{i}", f"s{i}"), session=f"s{i}") for i, n in enumerate(names)))
        code, out, _ = run_cli("report", "--db", self.db, "--format", "csv")
        self.assertEqual(code, 0)
        rows = list(csv.reader(io.StringIO(out, newline="")))
        self.assertEqual(rows[0], list(REPORT_CSV_COLUMNS))
        self.assertEqual(out.count("\r\n"), len(rows))  # CRLF rows; the embedded LF stays inside its quotes
        self.assertIn('"\'=SUM(1,2) ""q""\nline2"', out)
        cells = {r[1]: dict(zip(rows[0], r)) for r in rows[1:-1]}
        guarded = {"=SUM(1,2) \"q\"\nline2", "+cmd", "-x", "@at", "\tTab", "\rret"}
        expected = {("'" + n if n in guarded else n) for n in names}
        self.assertEqual(set(cells), expected)
        self.assertIn("modèle-✓ 模型", cells)  # normal and non-ASCII values are unchanged
        self.assertIn(OPUS, cells)
        self.assertIn("a=b, c", cells)
        row = cells[OPUS]
        self.assertEqual((row["row"], row["model_count"], row["status"], row["runs"], row["duration_median_ms"],
                          row["input_tokens"], row["tokens_basis"]),
                         ("group", "1", "success", "1", "12000", "100", "result"))
        total = dict(zip(rows[0], rows[-1]))
        self.assertEqual((total["row"], total["models"], total["model_count"], total["status"], total["runs"]),
                         ("total", "", "", "", str(len(names))))
        # JSON keeps exact names; text escapes control characters.
        doc = json.loads(run_cli("report", "--db", self.db, "--format", "json")[1])
        self.assertEqual({g["models"][0] for g in doc["groups"]}, set(names))
        text = run_cli("report", "--db", self.db)[1]
        self.assertNotIn("\t", text)
        self.assertNotIn("\r", text)
        self.assertIn("\\u0009Tab", text)
        self.assertIn("modèle-✓ 模型", text)

    def test_csv_cell_rules(self):
        self.assertEqual([csv_cell(v) for v in (None, 0, 12000, INT_MAX)], ["", "0", "12000", str(INT_MAX)])
        self.assertEqual(csv_cell(-5), "-5")  # numbers are never prefixed
        self.assertEqual([csv_cell(s) for s in ("-5", "=1+1", "+1", "@x", "\t1", "\r1")],
                         ["'-5", "'=1+1", "'+1", "'@x", "'\t1", "'\r1"])
        self.assertEqual([csv_cell(s) for s in ("claude-opus-4-5", "a-b", "x=y", "", "'quoted")],
                         ["claude-opus-4-5", "a-b", "x=y", "", "'quoted"])

    def test_mixed_model_text_and_csv_join(self):
        self.load(BATCH["d"])
        code, out, _ = run_cli("report", "--db", self.db, "--format", "csv")
        row = dict(zip(REPORT_CSV_COLUMNS, list(csv.reader(io.StringIO(out, newline="")))[1]))
        self.assertEqual((row["models"], row["model_count"]), (f"{HAIKU} + {OPUS}", "2"))
        code, out, _ = run_cli("report", "--db", self.db)
        self.assertEqual(code, 0)
        self.assertTrue(out.splitlines()[0].startswith("all"))
        self.assertIn(f"{HAIKU} + {OPUS}", out)
        self.assertIn("median 20.0s p95 20.0s", out)

    def test_exports_contain_no_content_paths_or_identifiers(self):
        canaries = ["CANARY_PROMPT_1f2e", "CANARY_TOOL_9a8b", "CANARY_MODEL_7c6d", "CANARY_SYNTH_5e4f",
                    "CANARY_CWD_3a2b", "CANARY_RESULT_1c0d", "CANARY_PATH_8f7e", "CANARY_STDERR_6d5c",
                    "CANARY_SESSION_4e3d", "CANARY_ERROR_2b1a"]
        sid = canaries[8]
        prompt = {"type": "user", "session_id": sid, "message": {"role": "user", "content": canaries[0]}}
        data = (jsonl(init(session=sid, model=OPUS, cwd="/home/" + canaries[4]), prompt,
                      assistant(canaries[2], model=OPUS, session=sid, usage=usage(), tool_use=True),
                      tool_result(canaries[1], is_error=True, session=sid),
                      synthetic(f"5-hour limit reached ∙ resets {canaries[3]}", error="rate_limit", session=sid),
                      synthetic("odd", error=canaries[9], session=sid),
                      result(is_error=True, text=canaries[5], session=sid))
                + canaries[7].encode() + b"\n")
        path = write(self.dir, canaries[6] + ".jsonl", data)
        code, out, err = run_cli("import", "--db", self.db, path)
        self.assertEqual(code, 0, err)
        sha = json.loads(run_cli("list", "--db", self.db, "--format", "json")[1])["runs"][0]["run"]
        for fmt in ("json", "csv", "text"):
            with self.subTest(fmt=fmt):
                code, out, _ = run_cli("report", "--db", self.db, "--format", fmt)
                self.assertEqual(code, 0)
                for c in canaries:
                    self.assertNotIn(c, out)
                for forbidden in (self.dir, self.db, os.path.basename(self.db), sha, sha[:12]):
                    self.assertNotIn(forbidden, out)
                self.assertIn(OPUS, out)

    def test_end_to_end_subprocess_is_utf8(self):
        self.load(run_log("u", "modèle-✓", res("u", "s-u"), session="s-u"))
        env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONPATH=PROJECT_DIR)
        for fmt in ("csv", "json", "text"):
            with self.subTest(fmt=fmt):
                p = subprocess.run([sys.executable, "-m", "runlens", "report", "--db", self.db, "--format", fmt],
                                   capture_output=True, cwd=PROJECT_DIR, env=env, timeout=120)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("modèle-✓".encode("utf-8"), p.stdout)

    def test_interrupt_and_closed_output(self):
        self.load(BATCH["a"])
        with mock.patch.object(Store, "report", side_effect=KeyboardInterrupt):
            self.assertEqual(run_cli("report", "--db", self.db)[0], 130)

        class Broken:
            def write(self, data):
                raise BrokenPipeError(32, "Broken pipe")

            def flush(self):
                pass

        err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with mock.patch.object(sys, "stdout", types.SimpleNamespace(buffer=Broken(), flush=lambda: None)), \
                mock.patch.object(sys, "stderr", err):
            self.assertEqual(main(["report", "--db", self.db, "--format", "csv"]), 4)


if __name__ == "__main__":
    unittest.main()
