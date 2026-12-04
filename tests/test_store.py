import copy
import os
import sqlite3
import unittest

from logkit import (analyze, assistant, basic_log, init, jsonl, rate_limit, result, synthetic, tempdir,
                    tool_result, usage)
from runlens.analyze import analyze_stream
from runlens.errors import DatabaseError
from runlens.store import SCHEMA_VERSION, Store


def count(db, sql):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql).fetchone()[0]
    finally:
        con.close()


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempdir()
        self.dir = self._tmp.name
        self.db = os.path.join(self.dir, "index.sqlite3")
        self.store = Store.open(self.db)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_schema_is_versioned_and_readable(self):
        self.assertEqual(count(self.db, "PRAGMA user_version"), SCHEMA_VERSION)
        self.assertEqual(count(self.db, "SELECT value FROM meta WHERE key = 'schema_version'"), "1")
        con = sqlite3.connect(self.db)
        try:
            tables = {r for (r,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()
        self.assertTrue({"meta", "run", "run_model", "attempt", "attempt_model_usage", "signal", "issue"} <= tables)

    def test_identical_bytes_are_stored_once(self):
        s = analyze(basic_log())
        self.assertEqual(self.store.add_run(s), "indexed")
        self.assertEqual(self.store.add_run(copy.deepcopy(s)), "unchanged")  # e.g. a renamed copy
        self.assertEqual(count(self.db, "SELECT count(*) FROM run"), 1)
        self.assertEqual(count(self.db, "SELECT count(*) FROM attempt"), 1)

    def test_same_session_different_bytes_are_distinct_runs(self):
        a = analyze(basic_log())
        b = analyze(basic_log() + jsonl(rate_limit("allowed")))
        self.assertEqual(a["run"]["session_id"], b["run"]["session_id"])
        self.assertEqual([self.store.add_run(a), self.store.add_run(b)], ["indexed", "indexed"])
        self.assertEqual(count(self.db, "SELECT count(DISTINCT sha256) FROM run"), 2)

    def test_filters_limit_and_stable_order(self):
        logs = [
            jsonl(init(model="claude-opus-4-5"), assistant(model="claude-opus-4-5"), result()),
            jsonl(init(model="claude-sonnet-4-5"), assistant(), result(subtype="error_max_turns", is_error=True)),
            jsonl(init(model="claude-opus-4-5", uuid="x"), assistant(model="claude-opus-4-5")),
            jsonl(init(model="claude-fable-5-2", uuid="y"), assistant(model="claude-fable-5-2"),
                  result(uuid="r9")),
        ]
        shas = []
        for data in logs:
            s = analyze(data)
            shas.append(s["run"]["sha256"])
            self.store.add_run(s)
        runs = lambda **kw: [r["run"] for r in self.store.list_runs(**kw)]
        self.assertEqual(runs(), shas[::-1])
        self.assertEqual(runs(), runs())
        self.assertEqual(runs(limit=2), shas[::-1][:2])
        self.assertEqual(runs(status="success"), [shas[3], shas[0]])
        self.assertEqual(runs(status="incomplete"), [shas[2]])
        self.assertEqual(runs(model="OPUS"), [shas[2], shas[0]])
        self.assertEqual(runs(model="opus", status="success"), [shas[0]])
        self.assertEqual(runs(model="fable-5"), [shas[3]])
        self.assertEqual(runs(model="'; DROP TABLE run; --"), [])
        self.assertEqual(count(self.db, "SELECT count(*) FROM run"), 4)
        row = self.store.list_runs(status="error")[0]
        self.assertEqual((row["status"], row["cause"], row["models"]), ("error", "max_turns", ["claude-sonnet-4-5"]))

    def test_signals_and_usage_rows_are_persisted(self):
        mu = {"m-a": {"inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": 3, "cacheCreationInputTokens": 4}}
        s = analyze(jsonl(init(), rate_limit("allowed_warning", "seven_day_opus", utilization=0.8),
                          assistant(), result(model_usage=mu)))
        self.store.add_run(s)
        self.assertEqual(count(self.db, "SELECT scope FROM signal WHERE signal_class = 'weekly_model'"), "opus")
        self.assertEqual(count(self.db, "SELECT resets_at FROM signal"), "2026-01-01T00:00:00Z")
        self.assertEqual(count(self.db, "SELECT output_tokens FROM attempt_model_usage WHERE model = 'm-a'"), 2)

    def test_failed_write_is_rolled_back(self):
        s = analyze(jsonl(init(), result(uuid="r1"), init(uuid="i2"), result(uuid="r2")))
        s["attempts"][1]["outcome"] = "bogus"  # violates a CHECK constraint on the second attempt
        with self.assertRaises(DatabaseError):
            self.store.add_run(s)
        for table in ("run", "run_model", "attempt", "issue"):
            self.assertEqual(count(self.db, f"SELECT count(*) FROM {table}"), 0)
        self.assertEqual(self.store.add_run(analyze(basic_log())), "indexed")  # still usable

    def test_only_aggregate_metadata_is_persisted(self):
        canaries = ["CANARY_PROMPT_1f2e", "CANARY_TOOL_9a8b", "CANARY_MODEL_7c6d", "CANARY_SYNTH_5e4f",
                    "CANARY_CWD_3a2b", "CANARY_RESULT_1c0d", "CANARY_PATH_8f7e", "CANARY_STDERR_6d5c"]
        prompt = {"type": "user", "session_id": "sess-1", "message": {"role": "user", "content": canaries[0]}}
        data = (jsonl(init(cwd="/home/" + canaries[4]), prompt, assistant(canaries[2], usage=usage(), tool_use=True),
                      tool_result(canaries[1], is_error=True),
                      synthetic(f"5-hour limit reached ∙ resets {canaries[3]}", error="rate_limit"),
                      result(is_error=True, text=canaries[5]))
                + canaries[7].encode() + b"\n")
        log_path = os.path.join(self.dir, canaries[6] + ".jsonl")
        with open(log_path, "wb") as f:
            f.write(data)
        with open(log_path, "rb") as f:
            s = analyze_stream(f)
        self.assertEqual(s["attempts"][0]["signals"][0]["resets_text"], canaries[3])  # shown, not stored
        self.store.add_run(s)
        self.store.close()
        with open(self.db, "rb") as f:
            blob = f.read()
        for c in canaries:
            self.assertNotIn(c.encode(), blob, c)
        self.assertFalse(os.path.exists(self.db + "-wal"))
        self.store = Store.open(self.db)

    def test_free_text_error_types_are_not_persisted(self):  # REVIEW L5
        canaries = ["CANARY ERROR FIELD 4b3a", "CANARY ETYPE 2a1b", "CANARY RL TYPE 9c8d"]
        s = analyze(jsonl(init(), assistant(), synthetic("Something odd", error=canaries[0]),
                          synthetic('API Error: 400 {"error":{"type":"%s"}}' % canaries[1]),
                          rate_limit("rejected", canaries[2]),
                          result(is_error=True, subtype="error_during_execution")))
        self.assertEqual([g["raw_type"] for g in s["attempts"][0]["signals"]], [None, None, None])
        self.store.add_run(s)
        self.store.close()
        with open(self.db, "rb") as f:
            blob = f.read()
        for c in canaries:
            self.assertNotIn(c.encode(), blob, c)
        self.store = Store.open(self.db)

    def test_read_only_open_refuses_an_empty_file(self):  # REVIEW L2
        empty = os.path.join(self.dir, "empty.sqlite3")
        open(empty, "wb").close()
        with self.assertRaises(DatabaseError):
            Store.open(empty, create=False)
        self.assertEqual(os.path.getsize(empty), 0)
        existing = Store.open(self.db, create=False)  # a real index still opens read-only
        try:
            self.assertEqual(existing.list_runs(), [])
        finally:
            existing.close()

    def test_version_and_foreign_database_errors(self):
        newer = os.path.join(self.dir, "newer.sqlite3")
        con = sqlite3.connect(newer)
        con.execute("PRAGMA user_version = 99")
        con.close()
        with self.assertRaises(DatabaseError):
            Store.open(newer)
        foreign = os.path.join(self.dir, "foreign.sqlite3")
        con = sqlite3.connect(foreign)
        con.execute("CREATE TABLE something(x)")
        con.commit()
        con.close()
        with self.assertRaises(DatabaseError):
            Store.open(foreign)
        garbage = os.path.join(self.dir, "garbage.sqlite3")
        with open(garbage, "wb") as f:
            f.write(b"this is not sqlite" * 100)
        with self.assertRaises(DatabaseError):
            Store.open(garbage)
        with self.assertRaises(DatabaseError):
            Store.open(os.path.join(self.dir, "missing.sqlite3"), create=False)


if __name__ == "__main__":
    unittest.main()
