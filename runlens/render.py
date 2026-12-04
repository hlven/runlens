"""Rendering: deterministic UTF-8 JSON, spreadsheet-safe CSV and concise, terminal-safe text."""
from __future__ import annotations

import csv
import io
import json
import math
import re

from . import PARSER_VERSION

# C0/C1 controls, DEL, ALM, LRM/RLM, line/paragraph separators, bidi embeddings and isolates.
_UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f؜‎‏ -‮⁦-⁩]")


def safe(value: object) -> str:
    """Escape control and bidi characters so log data cannot drive the terminal."""
    return _UNSAFE.sub(lambda m: f"\\u{ord(m.group()):04x}", str(value))


def to_json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _n(v: int | None) -> str:
    # Values read back from a database are not trusted to be integers (see list_text).
    return f"{v:,}" if _is_int(v) else "?"


def _usage(u: dict) -> str:
    if u.get("basis") is None:
        return "usage n/a"
    basis = safe(u["basis"])
    label = "estimate" if "estimate" in basis else basis
    return (f"in {_n(u['input_tokens'])} out {_n(u['output_tokens'])} "
            f"cache r {_n(u['cache_read_tokens'])} w {_n(u['cache_creation_tokens'])} ({label})")


def _duration(ms: int | None) -> str:
    if ms is None:
        return "-"
    s = ms // 1000
    if s < 60:
        return f"{ms / 1000:.1f}s"
    h, rem = divmod(s, 3600)
    return f"{h}h{rem // 60:02d}m" if h else f"{rem // 60}m{rem % 60:02d}s"


def _cost(v: float | None) -> str:
    if v is None:
        return ""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return "  $? (CLI est.)"
    return f"  ${v:.4f} (CLI est.)"


def _signal(g: dict) -> str:
    name = g["class"] + (f":{g['scope']}" if g["scope"] else "")
    parts = [name, g["status"]]
    if g["count"] > 1:
        parts.append(f"x{g['count']}")
    if g["http_status"] is not None:
        parts.append(str(g["http_status"]))
    if g["raw_type"] and g["raw_type"] != name:
        parts.append(f"({g['raw_type']})")
    if g["utilization"] is not None:
        parts.append(f"util {g['utilization']:g}")
    if g["resets_at"]:
        parts.append(f"resets {g['resets_at']}")
    elif g["resets_text"]:
        parts.append(f'resets "{g["resets_text"]}"')
    parts.append(f"[{g['rule']}{'' if g['terminal'] else ', non-terminal'}{', subagent' if g['in_subagent'] else ''}]")
    return safe(" ".join(parts))


def summary_text(s: dict) -> str:
    r = s["run"]
    lines = [
        f"run {r['sha256'][:12]}  {r['encoding']}  {r['lines']} lines  {r['events']} events  "
        f"{r['attempt_count']} attempt(s)  final: {r['status']}/{r['cause']}",
        f"total: {_usage(r['usage'])}{_cost(r['cost_usd'])}",
    ]
    if r["session_id"]:
        lines.append(f"session: {safe(r['session_id'])}{' (+ others)' if r['multiple_sessions'] else ''}")
    if r["issues"]:
        lines.append("issues: " + ", ".join(f"{i['kind']} {i['count']} ({i['severity']}, first line {i['first_line']})"
                                            for i in r["issues"]))
    for a in s["attempts"]:
        model = a["init_model"] or (a["models"][0] if a["models"] else "-")
        status = a["outcome"] if a["cause"] == "none" else f"{a['outcome']}/{a['cause']}"
        note = "" if a["cli_reported"] in (None, a["outcome"]) else f" (CLI reported {a['cli_reported']})"
        lines.append(f" #{a['ordinal']} {a['split_reason']:<14} lines {a['first_line']}-{a['last_line']}  "
                     f"{status}{note}  {safe(model)}  {_duration(a['duration_ms'])}  "
                     f"{_usage(a['usage'])}{_cost(a['cost_usd'])}")
        lines.extend(f"     {_signal(g)}" for g in a["signals"])
    if r["attempts_omitted"]:
        lines.append(f" ... {r['attempts_omitted']} more attempt(s) counted in totals but not listed")
    return "\n".join(lines) + "\n"


def list_text(rows: list[dict]) -> str:
    """Rows come from the database, which may have been edited by hand: every string is
    escaped and every number is checked before it is formatted."""
    if not rows:
        return "no runs\n"
    out = []
    for r in rows:
        status = safe(r["status"]) if r["cause"] == "none" else safe(f"{r['status']}/{r['cause']}")
        models = ",".join(r["models"]) or "-"
        attempts = str(r["attempt_count"]) if _is_int(r["attempt_count"]) else "?"
        issues = r["issue_count"]
        version = r.get("parser_version")
        out.append(f"{safe(r['run'])[:12]}  {safe(r['imported_at'])}  {status:<28} {attempts:>3} att  "
                   f"{safe(models)}  {_usage(r['usage'])}{_cost(r['cost_usd'])}"
                   f"{'  issues ' + _n(issues) if issues else ''}"
                   f"{'' if version == PARSER_VERSION else '  parser v' + safe(version)}")
    return "\n".join(out) + "\n"


# -- report -------------------------------------------------------------------------------
MODEL_JOIN = " + "  # CSV/text only; JSON keeps the exact list
_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
REPORT_CSV_COLUMNS = (
    "row", "models", "model_count", "status", "runs", "completed", "incomplete", "attempts",
    "duration_count", "duration_median_ms", "duration_p95_ms",
    "tokens_basis", "usage_runs_result", "usage_runs_estimate", "usage_runs_mixed", "usage_runs_none",
    "cumulative_usage_runs", *_TOKEN_KEYS)
# A cell starting with one of these is interpreted as a formula by common spreadsheets.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: object) -> str:
    """One CSV cell: unknown (None) is empty, numbers are written as-is, and text that a
    spreadsheet would evaluate as a formula is prefixed with an apostrophe."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def _report_csv_row(kind: str, g: dict) -> list:
    d, t, m = g["duration_ms"], g["tokens"], g["models"]
    b = t["runs_by_basis"]
    return [kind, None if m is None else MODEL_JOIN.join(m), None if m is None else len(m), g["status"],
            g["runs"], g["completed"], g["incomplete"], g["attempts"], d["count"], d["median"], d["p95"],
            t["basis"], b["result"], b["estimate"], b["mixed"], b["none"],
            t["runs_cumulative_usage_possible"], *(t[k] for k in _TOKEN_KEYS)]


def report_csv(rep: dict) -> str:
    """RFC 4180 CSV (CRLF rows; fields with quotes, commas or line breaks are quoted).
    Header, one ``group`` row per group in report order, then one ``total`` row."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(REPORT_CSV_COLUMNS)
    for g in rep["groups"]:
        w.writerow([csv_cell(v) for v in _report_csv_row("group", g)])
    w.writerow([csv_cell(v) for v in _report_csv_row("total", rep["total"])])
    return buf.getvalue()


def _report_line(label: str, g: dict) -> str:
    d, t = g["duration_ms"], g["tokens"]
    dur = f"duration n={d['count']}"
    if d["count"]:
        dur += f" median {_duration(d['median'])} p95 {_duration(d['p95'])}"
    if t["basis"] is None:
        tok = "tokens n/a"
    else:
        notes = [t["basis"]]
        if t["runs_by_basis"]["none"]:
            notes.append(f"{t['runs_by_basis']['none']} run(s) without usage")
        if t["runs_cumulative_usage_possible"]:
            notes.append(f"{t['runs_cumulative_usage_possible']} run(s) possibly cumulative")
        tok = (f"tokens in {_n(t['input_tokens'])} out {_n(t['output_tokens'])} "
               f"cache r {_n(t['cache_read_tokens'])} w {_n(t['cache_creation_tokens'])} ({'; '.join(notes)})")
    line = (f"{label:<10} {g['runs']:>5} run(s)  completed {g['completed']}  incomplete {g['incomplete']}  "
            f"attempts {g['attempts']}  {dur}  {tok}")
    if g["models"] is not None:
        line += "  " + (safe(MODEL_JOIN.join(g["models"])) if g["models"] else "(no model)")
    return line


def report_text(rep: dict) -> str:
    f = rep["filters"]
    lines = []
    if f["status"] is not None or f["model"] is not None:
        model = "any" if f["model"] is None else safe(repr(f["model"]))
        lines.append(f"filter: status={f['status'] or 'any'} model={model}")
    if not rep["total"]["runs"]:
        lines.append("no runs")
    else:
        lines.append(_report_line("all", rep["total"]))
        lines.extend(_report_line(g["status"], g) for g in rep["groups"])
    return "\n".join(lines) + "\n"
