"""SQLite index (schema v1). The only module that imports sqlite3.

Only aggregate metadata from a ``runlens.summary.v1`` dict is stored: digests, counters,
token usage, statuses, signal metadata and issue counts. No source paths, prompts,
model or tool text, diagnostic messages or reset wording are persisted.
"""
from __future__ import annotations

import datetime as dt
import math
import os
import sqlite3

from . import __version__
from .errors import DatabaseError

SCHEMA_VERSION = 1
_USAGE_COLS = "input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_creation_tokens INTEGER"
SCHEMA = f"""
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE run(
  run_id INTEGER PRIMARY KEY,
  sha256 TEXT NOT NULL UNIQUE CHECK(length(sha256) = 64),   -- identity: SHA-256 of the raw bytes
  byte_size INTEGER NOT NULL,
  encoding TEXT NOT NULL,
  line_count INTEGER NOT NULL,
  event_count INTEGER NOT NULL,
  parser_version INTEGER NOT NULL,
  imported_at TEXT NOT NULL,                                -- UTC, YYYY-MM-DDTHH:MM:SS.mmmZ
  status TEXT NOT NULL CHECK(status IN ('success', 'error', 'incomplete')),  -- final attempt
  cause TEXT NOT NULL,
  attempt_count INTEGER NOT NULL,
  attempts_omitted INTEGER NOT NULL,
  session_id TEXT,
  multiple_sessions INTEGER NOT NULL CHECK(multiple_sessions IN (0, 1)),
  usage_basis TEXT, {_USAGE_COLS}, cost_usd REAL,
  issue_count INTEGER NOT NULL,
  warn_count INTEGER NOT NULL);
CREATE INDEX run_status ON run(status);
CREATE TABLE run_model(
  run_id INTEGER NOT NULL REFERENCES run(run_id) ON DELETE CASCADE,
  model TEXT NOT NULL,
  model_fold TEXT NOT NULL,                                 -- casefolded, for --model filtering
  PRIMARY KEY(run_id, model));
CREATE TABLE attempt(
  run_id INTEGER NOT NULL REFERENCES run(run_id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
  split_reason TEXT NOT NULL CHECK(split_reason IN ('init', 'first_line', 'continuation', 'session_change')),
  missing_init INTEGER NOT NULL,
  first_line INTEGER NOT NULL,
  last_line INTEGER NOT NULL,
  session_id TEXT, cli_version TEXT, init_model TEXT, permission_mode TEXT,
  outcome TEXT NOT NULL CHECK(outcome IN ('success', 'error', 'incomplete')),
  cause TEXT NOT NULL,
  cli_reported TEXT, result_subtype TEXT, is_error INTEGER,
  duration_ms INTEGER, duration_api_ms INTEGER, num_turns INTEGER,
  cost_usd REAL, cost_key TEXT,
  usage_basis TEXT, {_USAGE_COLS},
  assistant_msgs INTEGER NOT NULL, synthetic_msgs INTEGER NOT NULL, tool_uses INTEGER NOT NULL,
  tool_errors INTEGER NOT NULL, subagent_lines INTEGER NOT NULL, permission_denials INTEGER,
  truncated INTEGER NOT NULL,
  PRIMARY KEY(run_id, ordinal));
CREATE TABLE attempt_model_usage(
  run_id INTEGER NOT NULL, ordinal INTEGER NOT NULL, model TEXT NOT NULL,
  {_USAGE_COLS}, web_search_requests INTEGER, cost_usd REAL,
  PRIMARY KEY(run_id, ordinal, model),
  FOREIGN KEY(run_id, ordinal) REFERENCES attempt(run_id, ordinal) ON DELETE CASCADE);
CREATE TABLE signal(
  run_id INTEGER NOT NULL, ordinal INTEGER NOT NULL, seq INTEGER NOT NULL,
  signal_class TEXT NOT NULL, family TEXT NOT NULL, scope TEXT,
  status TEXT NOT NULL CHECK(status IN ('rejected', 'warning', 'allowed', 'error')),
  tier TEXT NOT NULL CHECK(tier IN ('A', 'B', 'C')),
  rule TEXT NOT NULL, source TEXT NOT NULL, terminal INTEGER NOT NULL,
  count INTEGER NOT NULL, first_line INTEGER NOT NULL, last_line INTEGER NOT NULL,
  resets_at TEXT, utilization REAL, using_overage INTEGER, http_status INTEGER, raw_type TEXT,
  in_subagent INTEGER NOT NULL,
  PRIMARY KEY(run_id, ordinal, seq),
  FOREIGN KEY(run_id, ordinal) REFERENCES attempt(run_id, ordinal) ON DELETE CASCADE);
CREATE TABLE issue(
  run_id INTEGER NOT NULL REFERENCES run(run_id) ON DELETE CASCADE,
  kind TEXT NOT NULL, severity TEXT NOT NULL CHECK(severity IN ('info', 'warn')),
  count INTEGER NOT NULL, first_line INTEGER NOT NULL,
  PRIMARY KEY(run_id, kind))
"""
_USAGE = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
_INT_MAX = 2**63 - 1
_TOKEN_BASES = ("result", "estimate", "mixed")  # run.usage_basis values written by import
_STATUS_ORDER = "CASE status WHEN 'success' THEN 0 WHEN 'error' THEN 1 ELSE 2 END"
# Window functions (SQLite >= 3.25) compute every group's percentiles in one pass; older
# builds fall back to two OFFSET queries per group, with identical results.
_WINDOW_FUNCTIONS = sqlite3.sqlite_version_info >= (3, 25, 0)


def _ranked_percentiles(by_group: bool) -> str:
    """Appended to ``_report_cte``: nearest-rank p50 and p95 of the known durations, per
    (mkey, status) group or over all runs. ``rn`` is the 1-based rank in ascending order."""
    part = "PARTITION BY mkey, status " if by_group else ""
    keys = "mkey, status, " if by_group else ""
    group = " GROUP BY mkey, status" if by_group else ""
    return (f", ranked AS (SELECT mkey, status, dur,"
            f" row_number() OVER ({part}ORDER BY dur) AS rn, count(*) OVER ({part.strip()}) AS n"
            f" FROM r WHERE dur IS NOT NULL)\n"
            f"SELECT {keys}max(CASE WHEN rn = (50 * n + 99) / 100 THEN dur END),"
            f" max(CASE WHEN rn = (95 * n + 99) / 100 THEN dur END) FROM ranked{group}")


def _plain(value: object) -> object:
    """A stored value as safe output. Import writes only TEXT, INTEGER, finite REAL or NULL;
    a hand-edited or foreign row could hold a BLOB or a non-finite REAL, which JSON cannot
    represent, so such values are reported as unknown."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _run_filter(status: str | None, model: str | None) -> tuple[str, list]:
    """WHERE clause shared by ``list`` and ``report`` so both filters mean exactly the same:
    ``status`` is the run's final status, ``model`` a casefolded substring of any model used."""
    where, params = [], []
    if status is not None:
        where.append("run.status = ?")
        params.append(status)
    if model is not None:
        where.append("EXISTS (SELECT 1 FROM run_model m WHERE m.run_id = run.run_id"
                     " AND instr(m.model_fold, ?) > 0)")
        params.append(model.casefold())
    return (" WHERE " + " AND ".join(where) if where else ""), params


def _valid_count(expr: str) -> str:
    """A stored counter as a non-negative INTEGER, else NULL. Import only writes such values;
    anything else (a hand-edited or foreign row) can therefore only become 'unknown'."""
    return f"(CASE WHEN typeof({expr}) = 'integer' AND {expr} >= 0 THEN {expr} END)"


def _sat_sum(expr: str) -> str:
    """Exact SUM of non-negative 64-bit integers, saturating at 2**63-1; NULL if all are NULL.

    SQLite's sum() raises "integer overflow" (and would abort the whole query even inside an
    unused CASE branch), so the high and low 32-bit halves are summed separately; neither can
    overflow. Recombining overflows to REAL in SQLite, which min() then clamps.
    """
    hi = f"sum(({expr}) >> 32)"
    lo = f"sum(({expr}) & 4294967295)"
    return f"(CASE WHEN {hi} >= 2147483648 THEN {_INT_MAX} ELSE min(({hi} << 32) + {lo}, {_INT_MAX}) END)"


def _report_cte(where: str) -> str:
    """One row per filtered run with its group key and the values the report aggregates.

    mkey: the run's model names, sorted (BINARY = code-point order), each hex-encoded and joined
          with ','. Hex makes the key unambiguous for any name (commas, NULs, ' + '). The
          ``LIMIT -1`` keeps SQLite from ever dropping the subquery's ORDER BY as redundant.
    dur:  sum of duration_ms over the run's attempts; NULL unless every attempt is stored and
          has a duration (a partial sum would understate the run).
    """
    dur = _valid_count("a.duration_ms")
    basis_ok = "run.usage_basis IN ('result', 'estimate', 'mixed')"
    tokens = ",\n    ".join(f"CASE WHEN {basis_ok} THEN {_valid_count('run.' + k)} END AS {k}"
                            for k in _USAGE)
    return f"""WITH r AS (
  SELECT run.status AS status,
    (SELECT group_concat(hex(model), ',') FROM
       (SELECT model FROM run_model WHERE run_model.run_id = run.run_id ORDER BY model LIMIT -1)) AS mkey,
    {_valid_count('run.attempt_count')} AS attempts,
    CASE WHEN {basis_ok} THEN run.usage_basis END AS basis,
    {tokens},
    EXISTS (SELECT 1 FROM issue WHERE issue.run_id = run.run_id
            AND issue.kind = 'cumulative_usage_possible') AS cumulative,
    CASE WHEN run.attempts_omitted = 0 THEN
      (SELECT CASE WHEN count(*) > 0 AND count({dur}) = count(*) THEN {_sat_sum(dur)} END
         FROM attempt a WHERE a.run_id = run.run_id) END AS dur
  FROM run{where})
"""


_REPORT_AGG = ", ".join([
    "count(*)", "sum(status <> 'incomplete')", "sum(status = 'incomplete')",
    _sat_sum("attempts"), "count(dur)",
    *(f"sum(basis = '{b}')" for b in _TOKEN_BASES), "sum(basis IS NULL)", "sum(cumulative)",
    *(_sat_sum(k) for k in _USAGE)])


def _nearest_rank(n: int, pct: int) -> int:
    """1-based nearest-rank index ceil(pct/100 * n) for n >= 1."""
    return (pct * n + 99) // 100


def _models(key: str | None) -> list[str]:
    if key is None:
        return []
    return [bytes.fromhex(h).decode("utf-8", "replace") for h in key.split(",")]


def _report_entry(models: list[str] | None, status: str | None, agg: list, median, p95) -> dict:
    runs, completed, incomplete, attempts, dur_n, *rest = agg
    by_basis = dict(zip((*_TOKEN_BASES, "none"), (v or 0 for v in rest[:4])))
    seen = [b for b in _TOKEN_BASES if by_basis[b]]
    basis = None if not seen else seen[0] if len(seen) == 1 else "mixed"
    return {
        "models": models, "status": status,
        "runs": runs or 0, "completed": completed or 0, "incomplete": incomplete or 0,
        "attempts": attempts or 0,
        "duration_ms": {"count": dur_n or 0, "median": median, "p95": p95},
        "tokens": {"basis": basis, **dict(zip(_USAGE, rest[5:])), "runs_by_basis": by_basis,
                   "runs_cumulative_usage_possible": rest[4] or 0},
    }


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _public_time(stored: str | None) -> str | None:
    """Stored import times keep milliseconds; output uses the documented YYYY-MM-DDTHH:MM:SSZ."""
    if isinstance(stored, str) and len(stored) == 24 and stored[19] == "." and stored.endswith("Z"):
        return stored[:19] + "Z"
    return stored


def _b(v: bool | None) -> int | None:
    return None if v is None else int(v)


class Store:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @classmethod
    def open(cls, path: str, *, create: bool = True) -> "Store":
        if not create and not os.path.isfile(path):
            raise DatabaseError(f"database not found: {path}")
        try:
            conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        except sqlite3.Error as e:
            raise DatabaseError(f"cannot open database: {e}") from e
        store = cls(conn)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            store._ensure_schema(create)
        except sqlite3.Error as e:
            conn.close()
            raise DatabaseError(f"cannot use database: {e}") from e
        except DatabaseError:
            conn.close()
            raise
        return store

    def close(self) -> None:
        self._conn.close()

    def _ensure_schema(self, create: bool = True) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise DatabaseError(f"database schema v{version} is newer than this RunLens (v{SCHEMA_VERSION})")
        if not create:  # read-only use (list): never write a schema into an empty or foreign file
            raise DatabaseError("not a RunLens database (no schema)")
        with self._transaction():
            if self._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                return  # created concurrently
            if self._conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                raise DatabaseError("not a RunLens database (unversioned tables present)")
            for stmt in SCHEMA.split(";"):
                self._conn.execute(stmt)
            self._conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", [
                ("schema_version", str(SCHEMA_VERSION)), ("created_at", _now()),
                ("created_by", f"runlens {__version__}")])
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _transaction(self):
        store = self

        class _Tx:
            def __enter__(self):
                store._conn.execute("BEGIN IMMEDIATE")

            def __exit__(self, exc_type, exc, tb):
                if exc_type is None:
                    store._conn.execute("COMMIT")
                elif store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                return False

        return _Tx()

    # -- writes ---------------------------------------------------------------------------
    def add_run(self, summary: dict) -> str:
        """Insert one analyzed run atomically. Returns "indexed" or "unchanged" (same digest)."""
        try:
            with self._transaction():
                return self._insert(summary)
        except sqlite3.Error as e:
            raise DatabaseError(f"write failed: {e}") from e

    def _insert(self, s: dict) -> str:
        run = s["run"]
        c = self._conn
        if c.execute("SELECT 1 FROM run WHERE sha256 = ?", (run["sha256"],)).fetchone():
            return "unchanged"
        u = run["usage"]
        cur = c.execute(
            "INSERT INTO run(sha256, byte_size, encoding, line_count, event_count, parser_version,"
            " imported_at, status, cause, attempt_count, attempts_omitted, session_id, multiple_sessions,"
            " usage_basis, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,"
            " cost_usd, issue_count, warn_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run["sha256"], run["bytes"], run["encoding"], run["lines"], run["events"],
             s["parser_version"], _now(), run["status"], run["cause"], run["attempt_count"],
             run["attempts_omitted"], run["session_id"], int(run["multiple_sessions"]),
             u["basis"], *(u[k] for k in _USAGE), run["cost_usd"], run["issue_count"], run["warn_count"]))
        rid = cur.lastrowid
        c.executemany("INSERT INTO run_model(run_id, model, model_fold) VALUES (?,?,?)",
                      [(rid, m, m.casefold()) for m in run["models"]])
        for a in s["attempts"]:
            au, n = a["usage"], a["counts"]
            c.execute(
                "INSERT INTO attempt(run_id, ordinal, split_reason, missing_init, first_line, last_line,"
                " session_id, cli_version, init_model, permission_mode, outcome, cause, cli_reported,"
                " result_subtype, is_error, duration_ms, duration_api_ms, num_turns, cost_usd, cost_key,"
                " usage_basis, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,"
                " assistant_msgs, synthetic_msgs, tool_uses, tool_errors, subagent_lines,"
                " permission_denials, truncated)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, a["ordinal"], a["split_reason"], int(a["missing_init"]), a["first_line"],
                 a["last_line"], a["session_id"], a["cli_version"], a["init_model"],
                 a["permission_mode"], a["outcome"], a["cause"], a["cli_reported"],
                 a["result_subtype"], _b(a["is_error"]), a["duration_ms"], a["duration_api_ms"],
                 a["num_turns"], a["cost_usd"], a["cost_key"], au["basis"], *(au[k] for k in _USAGE),
                 n["assistant_msgs"], n["synthetic_msgs"], n["tool_uses"], n["tool_errors"],
                 n["subagent_lines"], n["permission_denials"], int(a["truncated"])))
            c.executemany(
                "INSERT INTO attempt_model_usage(run_id, ordinal, model, input_tokens, output_tokens,"
                " cache_read_tokens, cache_creation_tokens, web_search_requests, cost_usd)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                [(rid, a["ordinal"], m["model"], *(m[k] for k in _USAGE), m["web_search_requests"],
                  m["cost_usd"]) for m in au["by_model"]])
            c.executemany(
                "INSERT INTO signal(run_id, ordinal, seq, signal_class, family, scope, status, tier, rule,"
                " source, terminal, count, first_line, last_line, resets_at, utilization, using_overage,"
                " http_status, raw_type, in_subagent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(rid, a["ordinal"], i, g["class"], g["family"], g["scope"], g["status"], g["tier"],
                  g["rule"], g["source"], int(g["terminal"]), g["count"], g["first_line"],
                  g["last_line"], g["resets_at"], g["utilization"], _b(g["using_overage"]),
                  g["http_status"], g["raw_type"], int(g["in_subagent"]))
                 for i, g in enumerate(a["signals"], 1)])
        c.executemany(
            "INSERT INTO issue(run_id, kind, severity, count, first_line) VALUES (?,?,?,?,?)",
            [(rid, i["kind"], i["severity"], i["count"], i["first_line"]) for i in run["issues"]])
        return "indexed"

    # -- reads ----------------------------------------------------------------------------
    def stored_run(self, sha256: str) -> dict | None:
        """The stored analysis of a run (what ``list`` shows), or None if it is not indexed."""
        try:
            row = self._conn.execute(
                "SELECT status, cause, attempt_count, parser_version FROM run WHERE sha256 = ?",
                (sha256,)).fetchone()
        except sqlite3.Error as e:
            raise DatabaseError(f"query failed: {e}") from e
        if row is None:
            return None
        return dict(zip(("status", "cause", "attempt_count", "parser_version"), map(_plain, row)))

    def list_runs(self, *, status: str | None = None, model: str | None = None,
                  limit: int = 50) -> list[dict]:
        """Newest import first (descending run_id); filters are bound parameters."""
        where, params = _run_filter(status, model)
        sql = ("SELECT run_id, sha256, imported_at, status, cause, attempt_count, session_id,"
               " usage_basis, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,"
               " cost_usd, issue_count, warn_count, byte_size, line_count, parser_version FROM run")
        sql += where
        sql += " ORDER BY run_id DESC LIMIT ?"
        params.append(limit)
        try:
            rows = self._conn.execute(sql, params).fetchall()
            out = []
            for run_id, *r in rows:
                r = [_plain(v) for v in r]
                models = [m for (m,) in self._conn.execute(
                    "SELECT model FROM run_model WHERE run_id = ? ORDER BY model", (run_id,))
                    if isinstance(m, str)]
                out.append({
                    "run": r[0], "imported_at": _public_time(r[1]), "status": r[2], "cause": r[3],
                    "attempt_count": r[4], "session_id": r[5], "models": models,
                    "usage": {"basis": r[6], "input_tokens": r[7], "output_tokens": r[8],
                              "cache_read_tokens": r[9], "cache_creation_tokens": r[10]},
                    "cost_usd": r[11], "issue_count": r[12], "warn_count": r[13],
                    "bytes": r[14], "lines": r[15], "parser_version": r[16],
                })
            return out
        except sqlite3.Error as e:
            raise DatabaseError(f"query failed: {e}") from e

    def report(self, *, status: str | None = None, model: str | None = None) -> dict:
        """Aggregate runs by (sorted model set, final status) as ``runlens.report.v1``.

        All aggregation happens in SQLite; Python holds one row per output group. Every query
        runs inside one read transaction, so a concurrent import cannot make the groups, the
        total and the percentiles disagree. Nothing is written.
        """
        where, params = _run_filter(status, model)
        base = _report_cte(where)
        c = self._conn
        try:
            c.execute("BEGIN")
            try:
                rows = c.execute(base + f"SELECT mkey, status, {_REPORT_AGG} FROM r"
                                        f" GROUP BY mkey, status ORDER BY mkey, {_STATUS_ORDER}",
                                 params).fetchall()
                agg_total = list(c.execute(base + f"SELECT {_REPORT_AGG} FROM r", params).fetchone())
                if _WINDOW_FUNCTIONS:
                    # Two passes over the runs in total, instead of two per group.
                    by_group = {(mkey, st): (p50, p95) for mkey, st, p50, p95 in
                                c.execute(base + _ranked_percentiles(True), params)}
                    total_pct = tuple(c.execute(base + _ranked_percentiles(False), params).fetchone())
                else:
                    by_group = {(mkey, st): self._percentiles(base, params, " AND mkey IS ? AND status = ?",
                                                              [mkey, st], agg[4])
                                for mkey, st, *agg in rows}
                    total_pct = self._percentiles(base, params, "", [], agg_total[4])
                groups = [_report_entry(_models(mkey), st, agg, *by_group.get((mkey, st), (None, None)))
                          for mkey, st, *agg in rows]
                total = _report_entry(None, None, agg_total, *total_pct)
            finally:
                if c.in_transaction:
                    c.execute("ROLLBACK")  # read-only: nothing to commit
        except sqlite3.Error as e:
            raise DatabaseError(f"query failed: {e}") from e
        return {"schema": "runlens.report.v1", "filters": {"status": status, "model": model},
                "total": total, "groups": groups}

    def _percentiles(self, base: str, params: list, cond: str, cond_params: list,
                     n: int | None) -> tuple[int | None, int | None]:
        """Nearest-rank median (p50) and p95 of the known run durations; (None, None) if none."""
        if not n:
            return None, None
        sql = base + f"SELECT dur FROM r WHERE dur IS NOT NULL{cond} ORDER BY dur LIMIT 1 OFFSET ?"
        out = []
        for pct in (50, 95):
            row = self._conn.execute(sql, [*params, *cond_params, _nearest_rank(n, pct) - 1]).fetchone()
            out.append(row[0] if row else None)
        return out[0], out[1]
