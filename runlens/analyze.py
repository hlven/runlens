"""Pure analysis core: JSON decoding, provenance gate, attempt segmentation, status and usage.

Input is a stream of ``RawLine``; output is a JSON-ready ``runlens.summary.v1`` dict.
State is O(1) per line except for small, explicitly capped collections
(attempt details, signal groups, model names, the UUID de-duplication window).
Model text is reduced to a SHA-256 inside this module and never stored or returned.
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections import OrderedDict
from dataclasses import dataclass, field, fields
from typing import BinaryIO

from . import PARSER_VERSION, rules
from .errors import InvalidInputError
from .fields import clean_id, clean_str, iso_utc, to_bool, to_int, to_num
from .reader import DEFAULT_CHUNK_SIZE, DEFAULT_MAX_LINE_BYTES, LineReader, RawLine

MAX_ATTEMPT_DETAILS = 1000  # attempts beyond this are counted in totals but not listed
MAX_SIGNAL_GROUPS = 64  # distinct signal groups per attempt
MAX_MODELS = 32  # distinct model names per attempt and per run
DEDUP_WINDOW = 10_000  # recent UUIDs remembered for duplicate-line detection
KNOWN_TYPES = frozenset({"system", "assistant", "user", "result", "rate_limit_event", "stream_event"})
OVERFLOW_MODEL = "…"  # modelUsage row that aggregates the keys beyond MAX_MODELS (never a run model)

SEVERITY = {
    "blank_line": "info", "missing_final_newline": "info", "bom_in_stream": "info",
    "unknown_type": "info", "field_invalid": "info", "duplicate_line": "info",
    "synthetic_unclassified": "info", "dedup_window_exceeded": "info",
    "malformed_json": "warn", "truncated_tail": "warn", "invalid_utf8": "warn",
    "nonstandard_constant": "warn", "non_object_json": "warn", "untyped_object": "warn",
    "uuid_conflict": "warn", "unknown_rl_status": "warn", "rule_conflict": "warn",
    "signal_overflow": "warn", "cumulative_usage_possible": "warn", "model_overflow": "warn",
}  # oversize_line: info when the sniffed type is "user" (tool output), warn otherwise
_BAD_TAIL = frozenset({"malformed_json", "truncated_tail", "nonstandard_constant", "oversize_line"})
_CAUSE_BY_FAMILY = (("account", "account_limit"), ("ambiguous", "rate_limit_unspecified"),
                    ("transient", "capacity"), ("error", "api_error"))
_CAUSE_BY_SUBTYPE = {"error_max_turns": "max_turns", "error_max_budget_usd": "max_budget",
                     "error_during_execution": "execution_error"}
_SNAKE = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_CAMEL = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")


class _NonStandard(ValueError):
    pass


def _reject_constant(name: str) -> None:
    raise _NonStandard(name)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _add_int(a: int | None, b: int | None) -> int | None:
    """Saturating, None-aware sum of two non-negative 64-bit counters."""
    if b is None:
        return a
    return min((a or 0) + b, 2**63 - 1)


def _add_num(a: float | None, b: float | None) -> float | None:
    """None-aware sum of finite floats that saturates instead of overflowing to inf."""
    if b is None:
        return a
    return min((a or 0.0) + b, sys.float_info.max)


@dataclass(slots=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None

    def add(self, other: "Usage") -> None:
        for f in fields(self):
            v = getattr(other, f.name)
            if v is not None:
                setattr(self, f.name, min((getattr(self, f.name) or 0) + v, 2**63 - 1))

    def maximize(self, other: "Usage") -> None:
        for f in fields(self):
            v = getattr(other, f.name)
            if v is not None:
                setattr(self, f.name, max(getattr(self, f.name) or 0, v))

    def empty(self) -> bool:
        return all(getattr(self, f.name) is None for f in fields(self))

    def as_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}


@dataclass(slots=True)
class _Group:
    sig: rules.Signal
    in_subagent: bool
    count: int
    first_line: int
    last_line: int
    # Last occurrence inside the attempt proper (up to and including its result line).
    # Occurrences merged in from trailing post-result lines do not move it, so they can
    # never make a signal terminal: an event after the result cannot explain that result.
    pre_last: int = 0


@dataclass(slots=True)
class _Attempt:
    split_reason: str
    missing_init: bool
    first_line: int
    last_line: int
    session_id: str | None = None
    cli_version: str | None = None
    init_model: str | None = None
    permission_mode: str | None = None
    models: set = field(default_factory=set)
    substantive: bool = False  # has assistant/user/result/stream_event lines
    assistant_msgs: int = 0
    synthetic_msgs: int = 0
    tool_uses: int = 0
    tool_errors: int = 0
    subagent_lines: int = 0
    last_model_line: int = 0
    last_model_text_sha: str | None = None
    result: dict | None = None
    groups: dict = field(default_factory=dict)
    signals_dropped: int = 0
    estimate: Usage = field(default_factory=Usage)
    msg_id: str | None = None
    msg_usage: Usage | None = None
    truncated: bool = False


class Analyzer:
    """Feed ``RawLine`` objects, then call ``finish``. See README "Invocation boundaries"."""

    def __init__(self) -> None:
        self.issues: dict[str, list] = {}  # kind -> [severity, count, first_line, warn_count]
        self.attempts: list[dict] = []
        self.attempt_total = 0
        self.events = 0
        self.recognized = 0
        self._cur: _Attempt | None = None
        self._done: _Attempt | None = None  # closed, may still absorb trailing lines
        self._opened = 0
        self._last_init: dict | None = None
        self._last_session: str | None = None
        self._last_bad = False  # the most recent line was malformed/truncated/oversize
        self._prev_bad = False  # same flag for the line before the current event
        self._seen: OrderedDict[str, bytes] = OrderedDict()
        self._totals = Usage()
        self._cost: float | None = None
        self._bases: set[str] = set()
        self._models: set[str] = set()
        self._first_session: str | None = None
        self._multi_session = False
        self._final: tuple[str, str] | None = None

    # -- issues ---------------------------------------------------------------------------
    def _issue(self, kind: str, line: int, severity: str | None = None) -> None:
        sev = severity or SEVERITY[kind]
        warn = 1 if sev == "warn" else 0
        ent = self.issues.get(kind)
        if ent is None:
            self.issues[kind] = [sev, 1, line, warn]
        else:
            ent[1] += 1
            ent[3] += warn  # oversize_line mixes severities: count only the warn occurrences
            if warn:
                ent[0] = "warn"
        if kind in _BAD_TAIL and sev == "warn":
            self._last_bad = True

    def _field(self, conv, obj: dict, key: str, line: int, *args):
        """Coerce ``obj[key]``; a present but unusable value is reported as ``field_invalid``."""
        raw = obj.get(key)
        value = conv(raw, *args)
        if value is None and raw is not None:
            self._issue("field_invalid", line)
        return value

    # -- line decoding --------------------------------------------------------------------
    def feed(self, raw: RawLine) -> None:
        line = raw.line_no
        if raw.bom:
            self._issue("bom_in_stream", line)
        if raw.data is None:
            self._issue("oversize_line", line, "info" if raw.sniffed_type == "user" else "warn")
            return
        if not raw.data.strip():
            self._issue("blank_line", line)
            return
        try:
            text = raw.data.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.data.decode("utf-8", "replace")
            self._issue("invalid_utf8", line)
        try:
            obj = json.loads(text, parse_constant=_reject_constant)
        except _NonStandard:
            self._issue("nonstandard_constant", line)
            return
        except (ValueError, RecursionError):
            self._issue("malformed_json" if raw.terminated else "truncated_tail", line)
            return
        if not raw.terminated:
            self._issue("missing_final_newline", line)
        if not isinstance(obj, dict):
            self._issue("non_object_json", line)
            return
        typ = obj.get("type")
        if not isinstance(typ, str):
            self._issue("untyped_object", line)
            return
        self.events += 1
        if typ not in KNOWN_TYPES:
            self._issue("unknown_type", line)  # forward compatible: no other effect
            return
        uuid = clean_id(obj.get("uuid"))
        if uuid is not None:
            digest = hashlib.sha256(raw.data).digest()
            prev = self._seen.get(uuid)
            if prev == digest:
                self._issue("duplicate_line", line)
                return
            if prev is not None:
                self._issue("uuid_conflict", line)
            self._seen[uuid] = digest
            self._seen.move_to_end(uuid)
            if len(self._seen) > DEDUP_WINDOW:
                self._seen.popitem(last=False)
                if "dedup_window_exceeded" not in self.issues:
                    self._issue("dedup_window_exceeded", line)  # reported once
        # Ignored lines (unknown type, exact duplicate) return above and so do not reset the
        # bad-line flag: "truncated" vs "interrupted" depends on the last line that counts.
        self._prev_bad, self._last_bad = self._last_bad, False
        self.recognized += 1
        self._event(typ, obj, line)

    # -- segmentation ---------------------------------------------------------------------
    def _event(self, typ: str, obj: dict, line: int) -> None:
        sid = self._field(clean_id, obj, "session_id", line)
        if typ == "system" and obj.get("subtype") == "init":
            init = {
                "session_id": sid,
                "cli_version": self._field(clean_str, obj, "claude_code_version", line, 64),
                "init_model": self._field(clean_str, obj, "model", line, 128),
                "permission_mode": self._field(clean_str, obj, "permissionMode", line, 64),
            }
            # Lines immediately before an init that carry no model/user/result/stream content
            # (e.g. hook output) belong to this invocation, not to a phantom attempt. This holds
            # for every invocation of a concatenated log: before the first init the lines open a
            # "first_line" attempt, after an earlier invocation's result (in a new session) a
            # "session_change" one. Opening that attempt already finalized the previous
            # invocation, so folding it loses nothing.
            pre = self._cur
            if pre is not None and pre.split_reason in ("first_line", "session_change") \
                    and not pre.substantive and pre.result is None and pre.session_id in (None, sid):
                self._cur = None
            else:
                pre = None
            self._open("init", line, sid, init)
            if pre is not None:
                self._fold(self._cur, pre)
        else:
            self._ensure_open(line, sid)
        a = self._cur
        a.last_line = line
        if sid is not None and a.session_id is None:
            a.session_id = sid
        if a.session_id is not None:
            self._last_session = a.session_id
            if self._first_session is None:
                self._first_session = a.session_id
            elif a.session_id != self._first_session:
                self._multi_session = True
        in_sub = obj.get("parent_tool_use_id") is not None
        if in_sub:
            a.subagent_lines += 1
        if typ == "assistant":
            self._assistant(a, obj, line, in_sub)
        elif typ == "user":
            a.substantive = True
            msg = obj.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error") is True:
                    a.tool_errors += 1
        elif typ == "stream_event":
            a.substantive = True
        elif typ == "rate_limit_event":
            info = obj.get("rate_limit_info")
            if not isinstance(info, dict):
                self._issue("field_invalid", line)
                return
            if info.get("rateLimitType") is not None and rules.token(info.get("rateLimitType")) is None:
                self._issue("field_invalid", line)  # not a type token: raw_type stays NULL
            sig, issue = rules.classify_rate_limit(info)
            if issue:
                self._issue(issue, line)
            if sig:
                self._signal(a, sig, line, in_sub)
        elif typ == "result":
            self._result(a, obj, line)
            self._close(False)

    def _ensure_open(self, line: int, sid: str | None) -> None:
        a = self._cur
        if a is not None:
            if sid is not None and a.session_id is not None and sid != a.session_id:
                self._open("session_change", line, sid)
            return
        if self._opened == 0:
            reason = "first_line"
        elif sid is None or sid == self._last_session:
            reason = "continuation"
        else:
            reason = "session_change"
        self._open(reason, line, sid)

    def _open(self, reason: str, line: int, sid: str | None, init: dict | None = None) -> None:
        if self._cur is not None:
            self._close(self._prev_bad)
        if reason != "continuation":
            self._flush_done()
        meta = init
        if meta is None and reason == "continuation" and self._last_init is not None:
            # A continuation without its own session_id belongs to the most recent session,
            # which after a session_change is not necessarily the one the last init described.
            session = sid if sid is not None else self._last_session
            if self._last_init["session_id"] in (None, session):
                meta = self._last_init
        self._opened += 1
        a = _Attempt(reason, meta is None, line, line)
        if meta is not None:
            a.session_id = meta["session_id"]
            a.cli_version = meta["cli_version"]
            a.init_model = meta["init_model"]
            a.permission_mode = meta["permission_mode"]
            if meta["init_model"]:
                self._add_model(a, meta["init_model"], line)
        if init is not None:
            self._last_init = init
        self._cur = a

    def _close(self, truncated: bool) -> None:
        a, self._cur = self._cur, None
        a.truncated = truncated
        self._flush_message(a)
        if a.split_reason == "continuation" and not a.substantive and self._done is not None:
            self._merge(self._done, a)  # e.g. a rate_limit_event emitted after the result
            return
        self._flush_done()
        self._done = a

    def _merge(self, dst: _Attempt, src: _Attempt) -> None:
        """Append trailing post-result lines to the closed attempt ``dst``."""
        dst.last_line = src.last_line
        dst.subagent_lines += src.subagent_lines
        dst.signals_dropped += src.signals_dropped
        for key, g in src.groups.items():
            have = dst.groups.get(key)
            if have is not None:
                have.count += g.count
                have.last_line = g.last_line
                have.sig = g.sig  # pre_last is kept: post-result occurrences are not terminal
            elif len(dst.groups) < MAX_SIGNAL_GROUPS:
                g.pre_last = 0
                dst.groups[key] = g
            else:
                dst.signals_dropped += 1
                self._issue("signal_overflow", g.first_line)

    @staticmethod
    def _fold(dst: _Attempt, src: _Attempt) -> None:
        """Prepend non-substantive pre-init lines (``src``) to the freshly opened ``dst``."""
        dst.first_line = src.first_line
        dst.subagent_lines += src.subagent_lines
        dst.signals_dropped += src.signals_dropped
        dst.groups = {**src.groups, **dst.groups}  # dst is new, so it has no groups yet

    def _flush_done(self) -> None:
        if self._done is not None:
            self._finalize(self._done)
            self._done = None

    # -- per-type handlers ----------------------------------------------------------------
    def _add_model(self, a: _Attempt, model: str, line: int) -> None:
        dropped = False
        if model not in a.models:
            if len(a.models) < MAX_MODELS:
                a.models.add(model)
            else:
                dropped = True
        if model not in self._models:
            if len(self._models) < MAX_MODELS:
                self._models.add(model)
            else:
                dropped = True
        if dropped:
            self._issue("model_overflow", line)

    def _assistant(self, a: _Attempt, obj: dict, line: int, in_sub: bool) -> None:
        a.substantive = True
        msg = obj.get("message")
        if not isinstance(msg, dict):
            if msg is not None:
                self._issue("field_invalid", line)
            msg = {}
        model = clean_str(msg.get("model"), 128)
        error = obj.get("error")
        content = msg.get("content")
        blocks = content if isinstance(content, list) else ()
        texts = [b["text"] for b in blocks
                 if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
        if isinstance(content, str):
            texts = [content]
        synthetic = model == "<synthetic>" or obj.get("isApiErrorMessage") is True or isinstance(error, str)
        if synthetic:  # CLI-generated: the only assistant text that may be pattern-matched
            a.synthetic_msgs += 1
            if isinstance(error, str) and rules.token(error) is None:
                self._issue("field_invalid", line)  # free-text error: classified, never kept
            sig, issue = rules.classify_synthetic(error if isinstance(error, str) else None,
                                                  texts[0] if texts else None)
            if issue:
                self._issue(issue, line)
            if sig:
                self._signal(a, sig, line, in_sub)
            return
        # MODEL output: counted and hashed, never matched or stored.
        a.assistant_msgs += 1
        a.last_model_line = line
        if texts:
            a.last_model_text_sha = _sha(texts[-1])
        a.tool_uses += sum(1 for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use")
        if model:
            self._add_model(a, model, line)
        usage = self._usage(msg.get("usage"), _SNAKE, line)
        if usage is None:
            return
        mid = clean_id(msg.get("id"))
        # The CLI repeats a message's usage on each content-block line: take the max per
        # contiguous message id, then sum across messages ("message_max" estimate).
        if mid is None or mid != a.msg_id:
            self._flush_message(a)
            a.msg_id = mid
            a.msg_usage = Usage()
        a.msg_usage.maximize(usage)
        if mid is None:
            self._flush_message(a)

    @staticmethod
    def _flush_message(a: _Attempt) -> None:
        if a.msg_usage is not None:
            a.estimate.add(a.msg_usage)
        a.msg_id, a.msg_usage = None, None

    def _usage(self, d: object, keys: tuple, line: int) -> Usage | None:
        if not isinstance(d, dict):
            return None
        vals = [self._field(to_int, d, k, line) for k in keys]
        return None if all(v is None for v in vals) else Usage(*vals)

    def _result(self, a: _Attempt, obj: dict, line: int) -> None:
        a.substantive = True
        cost = cost_key = None
        for key in ("total_cost_usd", "total_cost", "cost_usd"):
            cost = self._field(to_num, obj, key, line)
            if cost is not None:
                cost_key = key
                break
        rows: dict[str, dict] = {}
        overflow_model = None
        mu = obj.get("modelUsage")
        if isinstance(mu, dict):
            for name in sorted(k for k in mu if isinstance(k, str)):
                entry = mu[name]
                model = clean_str(name, 128)
                u = self._usage(entry, _CAMEL, line) if model else None
                if u is None:
                    continue
                web = self._field(to_int, entry, "webSearchRequests", line)
                model_cost = self._field(to_num, entry, "costUSD", line)
                spill = model == overflow_model or (model not in rows and len(rows) >= MAX_MODELS)
                if spill:
                    # Beyond the cap: keep the totals complete in one aggregate row, which
                    # (being no model) is not added to the run's model set.
                    if overflow_model is None:
                        overflow_model = OVERFLOW_MODEL
                        while overflow_model in rows:
                            overflow_model += OVERFLOW_MODEL
                    model = overflow_model
                else:
                    self._add_model(a, model, line)
                row = rows.get(model)
                if row is None:
                    rows[model] = {"model": model, **u.as_dict(),
                                   "web_search_requests": web, "cost_usd": model_cost}
                    continue
                # Distinct raw keys that clean to the same name (truncation, lone surrogates):
                # one row per stored model name, usage merged rather than dropped.
                if not spill:
                    self._issue("field_invalid", line)
                merged = Usage(*(row[f.name] for f in fields(Usage)))
                merged.add(u)
                row.update(merged.as_dict())
                row["web_search_requests"] = _add_int(row["web_search_requests"], web)
                row["cost_usd"] = _add_num(row["cost_usd"], model_cost)
            if overflow_model is not None:
                self._issue("model_overflow", line)
        elif mu is not None:
            self._issue("field_invalid", line)
        by_model = list(rows.values())
        denials = obj.get("permission_denials")
        is_error = self._field(to_bool, obj, "is_error", line)
        a.result = {
            "subtype": self._field(clean_str, obj, "subtype", line, 64),
            "is_error": is_error,
            "duration_ms": self._field(to_int, obj, "duration_ms", line),
            "duration_api_ms": self._field(to_int, obj, "duration_api_ms", line),
            "num_turns": self._field(to_int, obj, "num_turns", line),
            "cost_usd": cost, "cost_key": cost_key,
            "permission_denials": len(denials) if isinstance(denials, list) else None,
            "usage": self._usage(obj.get("usage"), _SNAKE, line),
            "by_model": by_model,
        }
        # Streaming-input sessions emit one result per turn and may report running totals in
        # each, in which case the run totals overcount. Flag it; never guess the deltas.
        if a.split_reason == "continuation" and not a.missing_init and (
                cost is not None or by_model or a.result["usage"] is not None):
            self._issue("cumulative_usage_possible", line)
        # Tier-C gate: CLI-reported error, short text, not a copy of the last model text,
        # and no terminal blocking signal already explains the failure.
        text = obj.get("result")
        if is_error is True and isinstance(text, str) and len(text) <= 300 \
                and _sha(text) != a.last_model_text_sha \
                and not any(g.pre_last > a.last_model_line and g.sig.status in rules.BLOCKING
                            for g in a.groups.values()):
            sig = rules.classify_result_text(text)
            if sig:
                self._signal(a, sig, line, False)

    def _signal(self, a: _Attempt, sig: rules.Signal, line: int, in_sub: bool) -> None:
        key = (sig.cls, sig.scope, sig.status, sig.tier, sig.rule, sig.raw_type,
               sig.resets_at, sig.http_status, in_sub)
        g = a.groups.get(key)
        if g is not None:
            g.count += 1
            g.last_line = g.pre_last = line
            g.sig = sig  # keep the latest utilization / overage / reset wording
        elif len(a.groups) < MAX_SIGNAL_GROUPS:
            a.groups[key] = _Group(sig, in_sub, 1, line, line, line)
        else:
            a.signals_dropped += 1
            self._issue("signal_overflow", line)

    # -- derivation -----------------------------------------------------------------------
    def _finalize(self, a: _Attempt) -> None:
        self.attempt_total += 1
        signals = []
        blocking = []
        for g in sorted(a.groups.values(), key=lambda g: (g.first_line, g.sig.rule)):
            s = g.sig
            terminal = g.pre_last > a.last_model_line or s.source == "result_text"
            if terminal and s.status in rules.BLOCKING:
                blocking.append(s)
            signals.append({
                "class": s.cls, "family": s.family, "scope": s.scope, "status": s.status,
                "tier": s.tier, "rule": s.rule, "source": s.source, "terminal": terminal,
                "count": g.count, "first_line": g.first_line, "last_line": g.last_line,
                "resets_at": iso_utc(s.resets_at), "resets_text": s.resets_text,
                "utilization": s.utilization, "using_overage": s.using_overage,
                "http_status": s.http_status, "raw_type": s.raw_type, "in_subagent": g.in_subagent,
            })
        res = a.result
        if res is None:
            outcome, cli_reported = "incomplete", None
        else:
            cli_reported = "success" if res["subtype"] == "success" and res["is_error"] is False else "error"
            outcome = cli_reported
            # A "success" result after a terminal synthetic API failure is still a failure.
            if outcome == "success" and any(s.source == "synthetic_message" for s in blocking):
                outcome = "error"
        cause = self._cause(outcome, blocking, res, a.truncated)
        usage, basis = Usage(), None
        if res is not None and res["by_model"]:
            basis = "result_model_usage"
            for row in res["by_model"]:
                usage.add(Usage(*(row[f.name] for f in fields(Usage))))
        elif res is not None and res["usage"] is not None:
            basis, usage = "result_usage", res["usage"]
        elif not a.estimate.empty():
            basis, usage = "message_max_estimate", a.estimate
        if basis:
            self._bases.add(basis)
            self._totals.add(usage)
        cost = res["cost_usd"] if res else None
        if cost is not None:
            # Each cost is finite, but a sum of huge values can overflow to inf, which is not
            # valid JSON; saturate like the integer token totals do.
            self._cost = min((self._cost or 0.0) + cost, sys.float_info.max)
        self._final = (outcome, cause)
        if len(self.attempts) >= MAX_ATTEMPT_DETAILS:
            return
        self.attempts.append({
            "ordinal": self.attempt_total, "split_reason": a.split_reason, "missing_init": a.missing_init,
            "first_line": a.first_line, "last_line": a.last_line,
            "session_id": a.session_id, "cli_version": a.cli_version, "init_model": a.init_model,
            "permission_mode": a.permission_mode, "models": sorted(a.models),
            "outcome": outcome, "cause": cause, "cli_reported": cli_reported,
            "result_subtype": res["subtype"] if res else None,
            "is_error": res["is_error"] if res else None,
            "duration_ms": res["duration_ms"] if res else None,
            "duration_api_ms": res["duration_api_ms"] if res else None,
            "num_turns": res["num_turns"] if res else None,
            "cost_usd": cost, "cost_key": res["cost_key"] if res else None,
            "usage": {"basis": basis, **usage.as_dict(), "by_model": res["by_model"] if res else []},
            "signals": signals, "signals_dropped": a.signals_dropped,
            "counts": {"assistant_msgs": a.assistant_msgs, "synthetic_msgs": a.synthetic_msgs,
                       "tool_uses": a.tool_uses, "tool_errors": a.tool_errors,
                       "subagent_lines": a.subagent_lines,
                       "permission_denials": res["permission_denials"] if res else None},
            "truncated": a.truncated,
        })

    @staticmethod
    def _cause(outcome: str, blocking: list, res: dict | None, truncated: bool) -> str:
        if outcome == "success":
            return "none"
        families = {s.family for s in blocking}
        for family, cause in _CAUSE_BY_FAMILY:
            if family in families:
                return cause
        subtype = res["subtype"] if res else None
        if subtype in _CAUSE_BY_SUBTYPE:
            return _CAUSE_BY_SUBTYPE[subtype]
        if subtype and subtype.startswith("error_"):
            return "other_result_error"
        if res is None:
            return "truncated" if truncated else "interrupted"
        return "unknown"

    def truncated_encoding(self, line: int) -> None:
        """The input ended inside a UTF-16 code unit or surrogate pair; those bytes were dropped."""
        self._issue("truncated_tail", line)

    def finish(self) -> None:
        if self._cur is not None:
            self._close(self._last_bad)
        self._flush_done()

    def summary(self, *, sha256: str, byte_size: int, encoding: str, line_count: int) -> dict:
        bases = self._bases
        if not bases:
            basis = None
        elif bases == {"message_max_estimate"}:
            basis = "estimate"
        elif "message_max_estimate" in bases:
            basis = "mixed"
        else:
            basis = "result"
        cost = self._cost
        if cost is not None and cost < 2.0**53:  # larger doubles are integers: rounding is a no-op
            cost = round(cost, 6)
        status, cause = self._final or ("incomplete", "unknown")
        issues = [{"kind": k, "severity": v[0], "count": v[1], "first_line": v[2]}
                  for k, v in sorted(self.issues.items())]
        warn_count = sum(v[3] for v in self.issues.values())
        return {
            "schema": "runlens.summary.v1",
            "parser_version": PARSER_VERSION,
            "run": {
                "sha256": sha256, "bytes": byte_size, "encoding": encoding,
                "lines": line_count, "events": self.events,
                "status": status, "cause": cause,
                "attempt_count": self.attempt_total,
                "attempts_omitted": self.attempt_total - len(self.attempts),
                "session_id": self._first_session, "multiple_sessions": self._multi_session,
                "models": sorted(self._models),
                "usage": {"basis": basis, **self._totals.as_dict()},
                "cost_usd": cost,
                "issue_count": sum(i["count"] for i in issues),
                "warn_count": warn_count,
                "issues": issues,
            },
            "attempts": self.attempts,
        }


def analyze_stream(stream: BinaryIO, *, max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
                   chunk_size: int = DEFAULT_CHUNK_SIZE) -> dict:
    """Analyze one complete log. Raises InvalidInputError if nothing usable was found;
    OSError from the stream propagates to the caller."""
    reader = LineReader(stream, max_line_bytes=max_line_bytes, chunk_size=chunk_size)
    an = Analyzer()
    for raw in reader:
        an.feed(raw)
    if reader.byte_size == 0:
        raise InvalidInputError("empty input")
    if reader.truncated_encoding:
        an.truncated_encoding(max(reader.line_count, 1))
    an.finish()
    if an.recognized == 0:
        raise InvalidInputError("no recognized stream-json records")
    return an.summary(sha256=reader.sha256, byte_size=reader.byte_size,
                      encoding=reader.encoding, line_count=reader.line_count)
