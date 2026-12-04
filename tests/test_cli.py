import ast
import io
import json
import os
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import re
import sqlite3

from logkit import PROJECT_DIR, assistant, basic_log, init, jsonl, result, tempdir, write
from runlens.cli import main
from runlens.store import Store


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


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempdir()
        self.dir = self._tmp.name
        self.db = os.path.join(self.dir, "runs.sqlite3")
        self.log = write(self.dir, "run.jsonl", basic_log())

    def tearDown(self):
        self._tmp.cleanup()

    def test_summarize_json_is_deterministic_utf8(self):
        path = write(self.dir, "uni.jsonl", jsonl(init(model="modèle-✓"), assistant(), result()))
        code1, out1, _ = run_cli("summarize", path, "--format", "json")
        code2, out2, _ = run_cli("summarize", path, "--format", "json")
        self.assertEqual((code1, code2), (0, 0))
        self.assertEqual(out1, out2)
        doc = json.loads(out1)
        self.assertEqual(doc["schema"], "runlens.summary.v1")
        self.assertIn("modèle-✓", out1)  # raw UTF-8, not \u escapes
        self.assertEqual(list(doc["run"])[:3], ["sha256", "bytes", "encoding"])

    def test_summarize_stdin_and_text(self):
        code, out, _ = run_cli("summarize", "-", stdin=basic_log())
        self.assertEqual(code, 0)
        self.assertIn("final: success/none", out)
        self.assertIn("#1 init", out)

    def test_text_output_escapes_control_characters(self):
        path = write(self.dir, "esc.jsonl", jsonl(init(model="evil\x1b[31m‮model"), result()))
        code, out, _ = run_cli("summarize", path)
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("‮", out)
        self.assertIn("\\u001b", out)

    def test_partial_log_is_success_with_issues(self):
        path = write(self.dir, "cut.jsonl", basic_log()[:-25])
        code, out, _ = run_cli("summarize", path, "--format", "json")
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["run"]["status"], "incomplete")
        self.assertEqual(doc["run"]["cause"], "truncated")

    def test_exit_codes(self):
        empty = write(self.dir, "empty.jsonl", b"")
        junk = write(self.dir, "junk.jsonl", b"not json at all\n")
        notdb = write(self.dir, "notdb.sqlite3", b"x" * 4096)
        cases = [
            (("summarize", os.path.join(self.dir, "missing.jsonl")), 4),
            (("summarize", self.dir), 4),
            (("summarize", empty), 3),
            (("summarize", junk), 3),
            (("summarize",), 2),
            ((), 2),
            (("list", "--db", self.db, "--limit", "0"), 2),
            (("list", "--db", self.db, "--status", "weird"), 2),
            (("import", "--db", self.db, "-", "-"), 2),
            (("list", "--db", os.path.join(self.dir, "nope.sqlite3")), 5),
            (("import", "--db", notdb, self.log), 5),
            (("--help",), 0),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                self.assertEqual(run_cli(*argv)[0], expected)

    def test_huge_costs_keep_json_output_valid(self):
        path = write(self.dir, "cost.jsonl", jsonl(init(), result(cost=1e308, uuid="r1"),
                                                   init(uuid="i2"), result(cost=1e308, uuid="r2")))
        code, out, _ = run_cli("summarize", path, "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["run"]["cost_usd"], sys.float_info.max)
        self.assertEqual(run_cli("import", "--db", self.db, path)[0], 0)
        code, out, _ = run_cli("list", "--db", self.db, "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["runs"][0]["cost_usd"], sys.float_info.max)

    def test_unusable_path_or_stdin_is_an_input_error(self):
        bad = os.path.join(self.dir, "bad\x00name.jsonl")
        code, _, err = run_cli("summarize", bad)
        self.assertEqual(code, 4)
        self.assertNotIn("\x00", err)
        self.assertIn("\\u0000", err)
        code, out, _ = run_cli("import", "--db", self.db, bad, self.log)
        self.assertEqual(code, 4)
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["failed", "indexed"])
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with mock.patch.object(sys, "stdin", None), mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err):
            self.assertEqual(main(["summarize", "-"]), 4)

    def test_interrupt_returns_130(self):
        with mock.patch("runlens.cli.analyze_stream", side_effect=KeyboardInterrupt):
            self.assertEqual(run_cli("import", "--db", self.db, self.log)[0], 130)
        code, out, _ = run_cli("list", "--db", self.db, "--format", "json")
        self.assertEqual(json.loads(out)["runs"], [])

    def test_import_batch_dedup_and_partial_failure(self):
        renamed = write(self.dir, "renamed copy.jsonl", basic_log())
        other = write(self.dir, "other.jsonl", jsonl(init(), assistant()))
        code, out, err = run_cli("import", "--db", self.db, self.log, renamed,
                                 os.path.join(self.dir, "missing.jsonl"), other)
        self.assertEqual(code, 4)
        self.assertEqual([line.split()[0] for line in out.splitlines()],
                         ["indexed", "unchanged", "failed", "indexed"])
        self.assertIn("missing.jsonl", err)
        code, out, _ = run_cli("import", "--db", self.db, "-", stdin=basic_log())
        self.assertEqual((code, out.split()[0]), (0, "unchanged"))
        code, out, _ = run_cli("list", "--db", self.db, "--format", "json")
        runs = json.loads(out)["runs"]
        self.assertEqual([r["status"] for r in runs], ["incomplete", "success"])
        code, out, _ = run_cli("list", "--db", self.db, "--status", "success", "--limit", "1")
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("success", out)

    def test_import_expands_quotes_and_preserves_existing_literal_paths(self):
        directory = Path(self.dir)
        second = write(self.dir, "batch-b.jsonl", basic_log(text="second"))
        first = write(self.dir, "batch-a.jsonl", basic_log(text="first"))
        literal = write(self.dir, "[x].jsonl", basic_log(text="literal"))
        pattern = str(directory / "batch-*.jsonl")
        missing = str(directory / "missing-*.jsonl")
        code, out, err = run_cli("import", "--db", self.db, pattern, literal, missing)
        self.assertEqual(code, 4)
        self.assertIn("no files match", err)
        lines = out.splitlines()
        for line, path in zip(lines, (first, second, literal, missing), strict=True):
            self.assertTrue(line.endswith(path), line)
        self.assertEqual([line.split()[0] for line in lines], ["indexed", "indexed", "indexed", "failed"])

    def test_output_file_matches_stdout_bytes(self):
        path = write(self.dir, "uni.jsonl", jsonl(init(model="modèle-✓"), result()))
        self.assertEqual(run_cli("import", "--db", self.db, path)[0], 0)
        destination = Path(self.dir) / "export"
        destination.write_bytes(b"old export")
        for args in (
            ("summarize", path, "--format", "json"),
            ("list", "--db", self.db, "--format", "json"),
            ("report", "--db", self.db, "--format", "csv"),
        ):
            with self.subTest(args=args):
                code, expected, _ = run_cli(*args)
                self.assertEqual(code, 0)
                self.assertIn("modèle-✓", expected)
                self.assertEqual(run_cli(*args, "--output", str(destination)), (0, "", ""))
                self.assertEqual(destination.read_bytes(), expected.encode("utf-8"))

    def test_output_preserves_input_and_existing_file_on_failure(self):
        path = Path(self.log)
        before = path.read_bytes()
        self.assertEqual(run_cli("summarize", self.log, "-o", self.log)[0], 2)
        self.assertEqual(path.read_bytes(), before)
        destination = Path(self.dir) / "output.json"
        destination.write_bytes(b"previous output")
        with mock.patch.object(Path, "replace", side_effect=OSError("simulated write failure")):
            code, _, error = run_cli("summarize", self.log, "-o", str(destination))
        self.assertEqual(code, 4)
        self.assertIn("cannot write output", error)
        self.assertEqual(destination.read_bytes(), b"previous output")
        self.assertEqual(list(destination.parent.glob(".runlens-*")), [])

    def test_unchanged_import_reports_the_stored_analysis(self):
        data = jsonl(init(), result(text="x" * 2048))
        path = write(self.dir, "long-result.jsonl", data)
        code, out, _ = run_cli("import", "--db", self.db, "--max-line-bytes", "1024", path)
        self.assertEqual(code, 0)
        self.assertIn("incomplete/truncated", out)
        code, out, _ = run_cli("import", "--db", self.db, path)
        self.assertEqual(code, 0)
        self.assertIn("unchanged", out)
        self.assertIn("incomplete/truncated", out)

    def test_end_to_end_subprocess(self):
        env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONPATH=PROJECT_DIR)
        # Every model seen counts (init, assistant, modelUsage), so the assistant line must use the
        # same non-ASCII name for the exact-list assertion below to hold.
        path = write(self.dir, "e2e.jsonl", jsonl(init(model="claude-✓"), assistant(model="claude-✓"), result()))

        def run(*args, stdin=None):
            return subprocess.run([sys.executable, "-m", "runlens", *args], input=stdin, capture_output=True,
                                  cwd=PROJECT_DIR, env=env, timeout=120)

        p = run("summarize", path, "--format", "json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout.decode("utf-8"))["run"]["models"], ["claude-✓"])
        with open(path, "rb") as f:
            p = run("import", "--db", self.db, "-", stdin=f.read())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.startswith(b"indexed"))
        p = run("list", "--db", self.db, "--model", "CLAUDE", "--format", "json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(json.loads(p.stdout.decode("utf-8"))["runs"]), 1)
        p = run("--help")
        self.assertEqual(p.returncode, 0)
        self.assertIn(b"examples:", p.stdout)


class _BrokenBuffer:
    def write(self, data):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        pass


def broken_stream():
    """A text stream whose byte layer behaves like a closed pipe (deterministic, in-process)."""
    return types.SimpleNamespace(buffer=_BrokenBuffer(), flush=lambda: None)


def run_with_streams(argv, stdout, stderr):
    with mock.patch.object(sys, "stdout", stdout), mock.patch.object(sys, "stderr", stderr):
        return main(list(argv))


class ReviewRegressions(unittest.TestCase):
    """Findings from REVIEW.md that are visible at the CLI (M1, M2, L1, L2, L6)."""

    def setUp(self):
        self._tmp = tempdir()
        self.dir = self._tmp.name
        self.db = os.path.join(self.dir, "runs.sqlite3")
        self.log = write(self.dir, "run.jsonl", basic_log())

    def tearDown(self):
        self._tmp.cleanup()

    def count(self, sql):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(sql).fetchone()[0]
        finally:
            con.close()

    def test_colliding_model_names_do_not_abort_import(self):  # M1
        long = "m" * 130
        collide = write(self.dir, "collide.jsonl", jsonl(result(model_usage={
            long + "1": {"inputTokens": 1}, long + "2": {"inputTokens": 2}})))
        code, out, err = run_cli("import", "--db", self.db, collide, self.log)
        self.assertEqual(code, 0, err)
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["indexed", "indexed"])
        self.assertEqual(self.count("SELECT count(*) FROM run"), 2)
        self.assertEqual(self.count("SELECT input_tokens FROM attempt_model_usage WHERE model LIKE 'mmm%'"), 3)

    def test_closed_stdout_is_an_output_error_not_a_traceback(self):  # M2
        err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        self.assertEqual(run_with_streams(["summarize", self.log], broken_stream(), err), 4)
        err.flush()
        self.assertIn("output closed", err.buffer.getvalue().decode("utf-8"))
        closed = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        closed.close()  # writing raises ValueError: I/O operation on closed file
        self.assertEqual(run_with_streams(["summarize", self.log, "--format", "json"], closed, err), 4)

    def test_missing_stdout_or_stderr(self):  # M2
        err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        self.assertEqual(run_with_streams(["summarize", self.log], None, err), 4)
        self.assertEqual(run_with_streams(["summarize", self.log], out, None), 0)
        missing = os.path.join(self.dir, "missing.jsonl")
        self.assertEqual(run_with_streams(["summarize", missing], out, None), 4)  # diagnostic dropped
        self.assertEqual(run_with_streams(["summarize", missing], None, broken_stream()), 4)

    def test_output_error_stops_batch_import_keeping_committed_files(self):  # M2
        other = write(self.dir, "other.jsonl", jsonl(init(), assistant()))
        err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        code = run_with_streams(["import", "--db", self.db, self.log, other], broken_stream(), err)
        self.assertEqual(code, 4)
        self.assertEqual(self.count("SELECT count(*) FROM run"), 1)  # first file committed, then stop

    def test_out_of_range_and_undecodable_options_are_usage_errors(self):  # L1
        for argv in (("list", "--db", self.db, "--limit", str(2**63)),
                     ("import", "--db", self.db, self.log, "--max-line-bytes", str(2**63)),
                     ("list", "--db", self.db, "--model", "bad\udcffname")):
            with self.subTest(argv=argv[3:]):
                self.assertEqual(run_cli(*argv)[0], 2)
        self.assertEqual(run_cli("import", "--db", self.db, self.log)[0], 0)
        self.assertEqual(run_cli("list", "--db", self.db, "--limit", str(2**63 - 1))[0], 0)

    def test_non_persistent_database_names_are_rejected(self):  # L2
        for name in ("", ":memory:"):
            for cmd in ("import", "list"):
                with self.subTest(name=name, cmd=cmd):
                    argv = ("import", "--db", name, self.log) if cmd == "import" else ("list", "--db", name)
                    self.assertEqual(run_cli(*argv)[0], 2)

    def test_list_never_writes_a_schema_into_an_empty_file(self):  # L2
        empty = write(self.dir, "empty.sqlite3", b"")
        code, _, err = run_cli("list", "--db", empty)
        self.assertEqual(code, 5)
        self.assertIn("not a RunLens database", err)
        self.assertEqual(os.path.getsize(empty), 0)

    def test_imported_at_uses_documented_format(self):  # L6
        run_cli("import", "--db", self.db, self.log)
        code, out, _ = run_cli("list", "--db", self.db, "--format", "json")
        self.assertEqual(code, 0)
        stamp = json.loads(out)["runs"][0]["imported_at"]
        self.assertRegex(stamp, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(re.search(r"\.\d{3}Z$", self.count("SELECT imported_at FROM run")))  # stored as-is

    def test_interrupt_inside_open_transaction_rolls_back(self):
        original = Store._insert

        def insert_then_interrupt(store, summary):
            original(store, summary)  # every row is written inside the transaction ...
            raise KeyboardInterrupt  # ... then Ctrl-C arrives before COMMIT

        with mock.patch.object(Store, "_insert", insert_then_interrupt):
            self.assertEqual(run_cli("import", "--db", self.db, self.log)[0], 130)
        for table in ("run", "run_model", "attempt", "attempt_model_usage", "signal", "issue"):
            self.assertEqual(self.count(f"SELECT count(*) FROM {table}"), 0, table)
        self.assertEqual(run_cli("import", "--db", self.db, self.log)[1].split()[0], "indexed")


class NoNetworkImports(unittest.TestCase):
    def test_package_imports_are_local_only(self):
        banned = {"socket", "urllib", "http", "subprocess", "ftplib", "smtplib", "asyncio", "ssl"}
        pkg = os.path.join(PROJECT_DIR, "runlens")
        for name in sorted(os.listdir(pkg)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(pkg, name), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    mods = [node.module or ""]
                for mod in mods:
                    self.assertNotIn(mod.split(".")[0], banned, f"{name} imports {mod}")
                    if mod.split(".")[0] == "sqlite3":
                        self.assertEqual(name, "store.py")


if __name__ == "__main__":
    unittest.main()
