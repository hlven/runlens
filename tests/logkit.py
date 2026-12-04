"""Builders for synthetic stream-json fixtures (shapes follow observed Claude Code output)."""
from __future__ import annotations

import io
import json
import os
import tempfile

from runlens.analyze import analyze_stream

SID = "sess-1"
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(TESTS_DIR)


def tempdir() -> tempfile.TemporaryDirectory:
    """Scratch directory inside tests/ (removed afterwards); nothing is written elsewhere."""
    return tempfile.TemporaryDirectory(prefix="tmp_runlens_", dir=TESTS_DIR, ignore_cleanup_errors=True)


def write(directory: str, name: str, data: bytes) -> str:
    path = os.path.join(directory, name)
    with open(path, "wb") as f:
        f.write(data)
    return path


def init(session=SID, model="claude-sonnet-4-5", uuid="u-init", **extra):
    return {"type": "system", "subtype": "init", "session_id": session, "uuid": uuid, "model": model,
            "claude_code_version": "2.0.0", "permissionMode": "default", "cwd": "/home/me/project", **extra}


def assistant(text="ok", *, model="claude-sonnet-4-5", msg_id="msg_1", usage=None, session=SID,
              uuid=None, tool_use=False, parent=None, **extra):
    content = [{"type": "text", "text": text}] if text is not None else []
    if tool_use:
        content.append({"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}})
    msg = {"id": msg_id, "model": model, "role": "assistant", "content": content}
    if usage is not None:
        msg["usage"] = usage
    obj = {"type": "assistant", "message": msg, "session_id": session, "parent_tool_use_id": parent, **extra}
    if uuid:
        obj["uuid"] = uuid
    return obj


def synthetic(text, *, error=None, session=SID, parent=None):
    obj = assistant(text, model="<synthetic>", msg_id="synth", session=session, parent=parent)
    if error is not None:
        obj["error"] = error
        obj["isApiErrorMessage"] = True
    return obj


def tool_result(output="file.txt", *, is_error=False, session=SID):
    return {"type": "user", "session_id": session, "parent_tool_use_id": None,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": output, "is_error": is_error}]}}


def result(*, subtype="success", is_error=False, text="done", session=SID, usage=None, model_usage=None,
           cost=0.05, uuid="u-result", **extra):
    obj = {"type": "result", "subtype": subtype, "is_error": is_error, "duration_ms": 12000,
           "duration_api_ms": 9000, "num_turns": 2, "result": text, "session_id": session,
           "total_cost_usd": cost, "uuid": uuid, "permission_denials": [], **extra}
    if usage is not None:
        obj["usage"] = usage
    if model_usage is not None:
        obj["modelUsage"] = model_usage
    return obj


def rate_limit(status="allowed", rl_type="five_hour", resets_at=1767225600, session=SID, **info):
    rli = {"status": status, "resetsAt": resets_at, **info}
    if rl_type is not None:
        rli["rateLimitType"] = rl_type
    return {"type": "rate_limit_event", "rate_limit_info": rli, "session_id": session, "uuid": None}


def usage(i=10, o=20, cr=30, cc=40):
    return {"input_tokens": i, "output_tokens": o, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cc}


def jsonl(*objs, eol="\n", final_eol=True) -> bytes:
    text = eol.join(json.dumps(o, ensure_ascii=False) for o in objs)
    return (text + (eol if final_eol else "")).encode("utf-8")


def analyze(data: bytes, **kw) -> dict:
    return analyze_stream(io.BytesIO(data), **kw)


def basic_log(**kw) -> bytes:
    return jsonl(init(), assistant("hello", usage=usage()), tool_result(), assistant("bye", msg_id="msg_2"),
                 result(usage=usage(100, 200, 300, 400), **kw))
