"""Defensive coercion of arbitrary JSON values. Every helper returns None for unusable input."""
from __future__ import annotations

import datetime as dt
import math
import re

INT_MAX = 2**63 - 1
_EPOCH_MIN = 978307200  # 2001-01-01T00:00:00Z
_EPOCH_MAX = 4102444800  # 2100-01-01T00:00:00Z
_NUMERIC = re.compile(r"\d{1,16}(?:\.\d{1,9})?")


def clean_str(value: object, cap: int = 512) -> str | None:
    """Return a SQLite/JSON-safe string (lone surrogates -> U+FFFD), truncated to ``cap`` chars."""
    if not isinstance(value, str):
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        value = value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if len(value) > cap:
        value = value[: cap - 1] + "…"
    return value


def clean_id(value: object) -> str | None:
    """IDs are strings of 1..128 characters; anything else is unusable."""
    s = clean_str(value, 129)
    return s if s and len(s) <= 128 else None


def to_int(value: object) -> int | None:
    """Non-negative 64-bit integer; rejects bool, floats, strings and out-of-range values."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= INT_MAX else None


def to_num(value: object) -> float | None:
    """Finite, non-negative number as float; rejects bool and strings."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except OverflowError:
        return None
    return f if math.isfinite(f) and f >= 0 else None


def to_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def to_epoch(value: object) -> int | None:
    """Reset time -> epoch seconds (UTC). Accepts seconds, milliseconds, numeric
    strings and timezone-aware ISO-8601 strings; values outside 2001..2100 are dropped."""
    x: float | None = None
    if isinstance(value, str):
        s = value.strip()
        if _NUMERIC.fullmatch(s):
            x = float(s)
        else:
            try:
                d = dt.datetime.fromisoformat(s)
            except ValueError:
                return None
            if d.tzinfo is None:  # a naive time has no defined UTC instant
                return None
            x = d.timestamp()
    else:
        x = to_num(value)
    if x is None:
        return None
    if x > 1e11:
        x /= 1000.0
    return int(x) if _EPOCH_MIN <= x < _EPOCH_MAX else None


def iso_utc(epoch: int | None) -> str | None:
    if epoch is None:
        return None
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_present(obj: dict, key: str) -> bool:
    """True when ``key`` exists with a non-null value (used to report invalid fields)."""
    return obj.get(key, None) is not None
