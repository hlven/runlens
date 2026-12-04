"""Signal rules (pure). Only CLI-generated data ever reaches this module:

* tier A - structured fields: ``rate_limit_event.rate_limit_info`` (A1) and the
  ``error`` field of a synthetic assistant message (A2);
* tier B - anchored patterns on the text of a synthetic assistant message;
* tier C - the same patterns on ``result.result``, only when the analyzer's gate allows it.

Model output, tool payloads, user prompts and partial stream events are never passed in.
Field names and literals are seeds from observed CLI output, not a published contract.
"""
from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass

from .fields import clean_str, to_bool, to_epoch, to_num

FAMILY = {
    "five_hour": "account",
    "weekly_general": "account",
    "weekly_model": "account",
    "overage": "account",
    "account_unspecified": "account",
    "capacity": "transient",
    "rate_limit_unspecified": "ambiguous",
    "other_error": "error",
}
BLOCKING = ("rejected", "error")  # statuses that can explain a failure; allowed/warning never do
_TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def token(value: object) -> str | None:
    """An error/limit type token (``rate_limit``, ``seven_day_opus``, ``overloaded_error``).

    Anything else - free text, diagnostics, over-long values - is rejected so that
    ``raw_type`` can never carry message text into output or the database.
    """
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else None


@dataclass(frozen=True, slots=True)
class Signal:
    cls: str
    status: str  # rejected | warning | allowed | error
    tier: str  # A | B | C
    rule: str
    source: str  # rate_limit_event | synthetic_message | result_text
    scope: str | None = None  # weekly_model only, e.g. "opus", "sonnet", "fable"
    raw_type: str | None = None
    resets_at: int | None = None  # epoch seconds, UTC
    resets_text: str | None = None  # verbatim CLI wording, never converted, never persisted
    utilization: float | None = None
    using_overage: bool | None = None
    http_status: int | None = None

    @property
    def family(self) -> str:
        return FAMILY[self.cls]


# --- A1: rate_limit_event --------------------------------------------------------------
_RL_STATUS = {"rejected": "rejected", "allowed_warning": "warning", "allowed": "allowed"}
_WEEKLY_MODEL = re.compile(r"seven_day_([a-z0-9_]{1,32})")


def classify_rate_limit(info: dict) -> tuple[Signal | None, str | None]:
    """Return (signal, issue_kind). Unknown statuses yield an issue and no signal."""
    raw_status = info.get("status")
    status = _RL_STATUS.get(raw_status) if isinstance(raw_status, str) else None
    if status is None:
        return None, "unknown_rl_status"
    raw = token(info.get("rateLimitType"))
    scope = None
    if raw == "five_hour":
        cls = "five_hour"
    elif raw == "seven_day":
        cls = "weekly_general"
    elif raw == "overage":
        cls = "overage"
    elif raw and (m := _WEEKLY_MODEL.fullmatch(raw)):
        cls, scope = "weekly_model", m.group(1)  # seven_day_opus/sonnet/fable/...
    else:
        cls = "account_unspecified"
    util = info.get("utilization")
    return Signal(
        cls, status, "A", "A1", "rate_limit_event", scope=scope, raw_type=raw,
        resets_at=to_epoch(info.get("resetsAt")),
        utilization=float(util) if to_num(util) is not None else None,
        using_overage=to_bool(info.get("isUsingOverage")),
    ), None


# --- B: anchored patterns on CLI-generated text ----------------------------------------------
_TEXT_RULES = (
    ("B1a", re.compile(r"Claude AI usage limit reached\|(\d{10})$"), "account_unspecified"),
    ("B1b", re.compile(r"Claude (?:AI )?usage limit reached\b"), "account_unspecified"),
    ("B2", re.compile(r"(?:5-hour|Session) limit reached\b"), "five_hour"),
    ("B4", re.compile(r"Weekly limit reached\b"), "weekly_general"),
    ("B3", re.compile(r"(?!Weekly\b)([A-Z][\w .-]{1,23}?) weekly limit reached\b"), "weekly_model"),
    ("B6", re.compile(r"Repeated 529 Overloaded errors\b"), "capacity"),
)
_API_ERROR = re.compile(r"API Error: (\d{3})\b\s*(.*)", re.S)
_RESETS = re.compile(r"\bresets?\s+(?:at\s+)?(.{1,120}?)\.?$")
_CAPACITY_TYPES = ("overloaded_error", "api_error")


def _status_for(cls: str) -> str:
    return "error" if cls in ("capacity", "other_error") else "rejected"


def match_text(text: str) -> Signal | None:
    """Tier-B classification of CLI-generated text (first line, <= 300 chars)."""
    head = text[:4096]
    first = head.split("\n", 1)[0].strip()[:300]
    for rule, rx, cls in _TEXT_RULES:
        m = rx.match(first)
        if not m:
            continue
        resets_at = scope = resets_text = None
        if rule == "B1a":
            resets_at = to_epoch(int(m.group(1)))
        elif rule != "B6":
            r = _RESETS.search(first)
            resets_text = clean_str(r.group(1), 120) if r else None  # lone surrogates -> U+FFFD
        if rule == "B3":
            scope = m.group(1).strip().lower().replace(" ", "_")
        return Signal(cls, _status_for(cls), "B", rule, "synthetic_message", scope=scope,
                      resets_at=resets_at, resets_text=resets_text)
    m = _API_ERROR.match(head.strip())
    if m:
        code = int(m.group(1))
        etype = None
        try:
            body = json.loads(m.group(2).strip()) if m.group(2).strip() else None
        except (ValueError, RecursionError):
            body = None
        if isinstance(body, dict):
            err = body.get("error")
            etype = token(err.get("type") if isinstance(err, dict) else body.get("type"))
        if code >= 500 or etype in _CAPACITY_TYPES:
            cls = "capacity"
        elif code == 429 or etype == "rate_limit_error":
            cls = "rate_limit_unspecified"
        else:
            cls = "other_error"
        return Signal(cls, _status_for(cls), "B", "B5", "synthetic_message", raw_type=etype, http_status=code)
    return None


# --- A2 + B: synthetic assistant messages ---------------------------------------------------
def classify_synthetic(error: str | None, text: str | None) -> tuple[Signal | None, str | None]:
    """Combine the structured ``error`` field (A2) with the text patterns (B)."""
    a = None
    if error is not None:
        raw = token(error)  # free text is never kept; the analyzer reports it as field_invalid
        if raw == "rate_limit":
            cls = "rate_limit_unspecified"
        elif raw in ("server_error", "overloaded", "overloaded_error"):
            cls = "capacity"
        else:
            cls = "other_error"
        a = Signal(cls, _status_for(cls), "A", "A2", "synthetic_message", raw_type=raw)
    b = match_text(text) if text else None
    if a and b:
        if a.cls == "rate_limit_unspecified" and b.family == "account":
            return dataclasses.replace(b, rule="A2+" + b.rule, tier="B", raw_type=a.raw_type), None
        if a.family == b.family:
            return dataclasses.replace(b, rule="A2+" + b.rule, tier="A", raw_type=b.raw_type or a.raw_type), None
        return a, "rule_conflict"
    if b or a:
        return b or a, None
    return None, "synthetic_unclassified"


def classify_result_text(text: str) -> Signal | None:
    """Tier C: the B rules applied to ``result.result`` (caller enforces the gate)."""
    b = match_text(text)
    if b is None:
        return None
    return dataclasses.replace(b, tier="C", rule="C1/" + b.rule, source="result_text")
