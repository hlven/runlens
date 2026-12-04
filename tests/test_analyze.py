import json
import sys
import unittest

from logkit import (SID, analyze, assistant, basic_log, init, jsonl, rate_limit, result, synthetic,
                    tool_result, usage)
from runlens.errors import InvalidInputError

LIMIT_TEXTS = [
    "Claude AI usage limit reached|1760000000",
    "5-hour limit reached ∙ resets 3pm",
    "Weekly limit reached ∙ resets Mon 9am",
    "Opus weekly limit reached",
    "API Error: 529 {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\"}}",
    "Repeated 529 Overloaded errors",
]


def sigs(summary, ordinal=1):
    return summary["attempts"][ordinal - 1]["signals"]


def issues(summary):
    return {i["kind"]: (i["severity"], i["count"]) for i in summary["run"]["issues"]}


class UsageTotals(unittest.TestCase):
    def test_model_usage_preferred_and_counted_once(self):
        mu = {"claude-opus-4-5": {"inputTokens": 100, "outputTokens": 50, "cacheReadInputTokens": 1000,
                                  "cacheCreationInputTokens": 10, "costUSD": 0.5, "webSearchRequests": 1},
              "claude-haiku-4-5": {"inputTokens": 7, "outputTokens": 3, "cacheReadInputTokens": 0,
                                   "cacheCreationInputTokens": 0, "costUSD": 0.01}}
        data = jsonl(init(), assistant("a", usage=usage(999, 999, 999, 999)),
                     result(usage=usage(100, 50, 1000, 10), model_usage=mu, cost=0.51))
        s = analyze(data)
        u = s["attempts"][0]["usage"]
        self.assertEqual(u["basis"], "result_model_usage")
        self.assertEqual((u["input_tokens"], u["output_tokens"], u["cache_read_tokens"],
                          u["cache_creation_tokens"]), (107, 53, 1000, 10))
        self.assertEqual([m["model"] for m in u["by_model"]], ["claude-haiku-4-5", "claude-opus-4-5"])
        self.assertEqual(s["run"]["usage"]["input_tokens"], 107)
        self.assertEqual(s["run"]["usage"]["basis"], "result")
        self.assertEqual(s["run"]["cost_usd"], 0.51)
        self.assertIn("claude-haiku-4-5", s["run"]["models"])

    def test_result_usage_and_legacy_cost_key(self):
        data = jsonl(init(), assistant(usage=usage(5, 5, 5, 5)), result(usage=usage(1, 2, 3, 4), cost=None))
        data = data.replace(b'"total_cost_usd": null', b'"total_cost": 0.25')
        a = analyze(data)["attempts"][0]
        self.assertEqual(a["usage"]["basis"], "result_usage")
        self.assertEqual(a["usage"]["output_tokens"], 2)
        self.assertEqual((a["cost_usd"], a["cost_key"]), (0.25, "total_cost"))

    def test_estimate_without_result_takes_max_per_message(self):
        data = jsonl(init(),
                     assistant("p1", msg_id="m1", usage=usage(10, 1, 100, 5)),
                     assistant("p2", msg_id="m1", usage=usage(10, 7, 100, 5)),
                     assistant(None, msg_id="m1", usage=usage(10, 9, 100, 5), tool_use=True),
                     synthetic("API Error: 500 boom"),
                     assistant("next", msg_id="m2", usage=usage(1, 1, 1, 1)))
        u = analyze(data)["attempts"][0]["usage"]
        self.assertEqual(u["basis"], "message_max_estimate")
        self.assertEqual((u["input_tokens"], u["output_tokens"], u["cache_read_tokens"],
                          u["cache_creation_tokens"]), (11, 10, 101, 6))

    def test_run_models_are_every_model_seen(self):
        mu = {"claude-haiku-4-5": {"inputTokens": 1, "outputTokens": 1, "cacheReadInputTokens": 0,
                                   "cacheCreationInputTokens": 0}}
        s = analyze(jsonl(init(model="claude-opus-4-5"), assistant(model="claude-sonnet-4-5"),
                          synthetic("No response requested."), result(model_usage=mu)))
        expected = ["claude-haiku-4-5", "claude-opus-4-5", "claude-sonnet-4-5"]  # sorted; no "<synthetic>"
        self.assertEqual(s["run"]["models"], expected)
        self.assertEqual(s["attempts"][0]["models"], expected)

    def test_huge_costs_saturate_instead_of_overflowing(self):
        data = jsonl(init(), result(cost=1e308, uuid="r1"), init(uuid="i2"), result(cost=1e308, uuid="r2"))
        s = analyze(data)
        self.assertEqual(s["run"]["cost_usd"], sys.float_info.max)
        json.dumps(s, allow_nan=False)  # still valid JSON

    def test_run_totals_sum_each_attempt_once(self):
        data = jsonl(init(), result(usage=usage(1, 1, 1, 1), cost=0.1, uuid="r1"),
                     init(uuid="i2"), result(usage=usage(2, 2, 2, 2), cost=0.2, uuid="r2"))
        s = analyze(data)
        self.assertEqual(s["run"]["usage"]["output_tokens"], 3)
        self.assertEqual(s["run"]["cost_usd"], 0.3)


class RateLimitScopes(unittest.TestCase):
    def test_structured_scopes(self):
        types = ["five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet", "seven_day_fable",
                 "overage", None, "brand_new_window"]
        data = jsonl(init(), *(rate_limit("allowed_warning", t, utilization=0.9) for t in types), result())
        got = [(g["class"], g["scope"], g["status"], g["raw_type"]) for g in sigs(analyze(data))]
        self.assertEqual(got, [
            ("five_hour", None, "warning", "five_hour"),
            ("weekly_general", None, "warning", "seven_day"),
            ("weekly_model", "opus", "warning", "seven_day_opus"),
            ("weekly_model", "sonnet", "warning", "seven_day_sonnet"),
            ("weekly_model", "fable", "warning", "seven_day_fable"),
            ("overage", None, "warning", "overage"),
            ("account_unspecified", None, "warning", None),
            ("account_unspecified", None, "warning", "brand_new_window"),
        ])

    def test_statuses_and_reset_times(self):
        cases = [("allowed", 1767225600, "allowed", "2026-01-01T00:00:00Z"),
                 ("allowed_warning", 1767225600000, "warning", "2026-01-01T00:00:00Z"),
                 ("rejected", "2026-01-01T01:00:00+01:00", "rejected", "2026-01-01T00:00:00Z"),
                 ("allowed", 0, "allowed", None),
                 ("allowed", "2026-01-01T00:00:00", "allowed", None),  # naive: no UTC instant
                 ("allowed", True, "allowed", None)]
        for raw_status, resets, status, iso in cases:
            with self.subTest(raw_status=raw_status, resets=resets):
                s = analyze(jsonl(init(), rate_limit(raw_status, resets_at=resets), assistant(), result()))
                g = sigs(s)[0]
                self.assertEqual((g["status"], g["resets_at"]), (status, iso))
        s = analyze(jsonl(init(), rate_limit("mystery"), assistant(), result()))
        self.assertEqual(sigs(s), [])
        self.assertEqual(issues(s)["unknown_rl_status"], ("warn", 1))

    def test_rejected_then_more_output_is_not_terminal(self):
        s = analyze(jsonl(init(), rate_limit("rejected", "five_hour", isUsingOverage=True),
                          assistant("continuing on overage"), result()))
        g = sigs(s)[0]
        self.assertFalse(g["terminal"])
        self.assertTrue(g["using_overage"])
        self.assertEqual((s["run"]["status"], s["run"]["cause"]), ("success", "none"))

    def test_terminal_rejection_without_result(self):
        s = analyze(jsonl(init(), assistant(), rate_limit("rejected", "seven_day_opus")))
        self.assertEqual((s["run"]["status"], s["run"]["cause"]), ("incomplete", "account_limit"))

    def test_allowed_events_never_explain_failure(self):
        s = analyze(jsonl(init(), assistant(), rate_limit("allowed")))
        self.assertEqual(s["run"]["cause"], "interrupted")


class SyntheticAndResultSignals(unittest.TestCase):
    def test_a2_with_account_text(self):
        s = analyze(jsonl(init(), assistant(), synthetic("5-hour limit reached ∙ resets 3pm", error="rate_limit"),
                          result(subtype="success", is_error=True, text="5-hour limit reached ∙ resets 3pm")))
        [g] = sigs(s)
        self.assertEqual((g["class"], g["rule"], g["tier"], g["resets_text"], g["terminal"]),
                         ("five_hour", "A2+B2", "B", "3pm", True))
        self.assertEqual((s["run"]["status"], s["run"]["cause"]), ("error", "account_limit"))

    def test_a2_with_unrecognized_text(self):
        [g] = sigs(analyze(jsonl(init(), synthetic("Something odd happened", error="rate_limit"))))
        self.assertEqual((g["class"], g["tier"], g["rule"]), ("rate_limit_unspecified", "A", "A2"))

    def test_text_rules(self):
        cases = {
            "Claude AI usage limit reached|1767225600": ("account_unspecified", None, "B1a"),
            "Sonnet 4.5 weekly limit reached ∙ resets Oct 6": ("weekly_model", "sonnet_4.5", "B3"),
            "Fable weekly limit reached": ("weekly_model", "fable", "B3"),
            "Weekly limit reached": ("weekly_general", None, "B4"),
            "Session limit reached ∙ resets 5pm": ("five_hour", None, "B2"),
            "Repeated 529 Overloaded errors": ("capacity", None, "B6"),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                [g] = sigs(analyze(jsonl(init(), synthetic(text))))
                self.assertEqual((g["class"], g["scope"], g["rule"]), expected)
        [g] = sigs(analyze(jsonl(init(), synthetic("Claude AI usage limit reached|1767225600"))))
        self.assertEqual(g["resets_at"], "2026-01-01T00:00:00Z")

    def test_api_error_variants(self):
        cases = [
            ('API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}', "capacity", "overloaded_error"),
            ("API Error: 500 Internal server error", "capacity", None),
            ('API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}', "rate_limit_unspecified",
             "rate_limit_error"),
            ('API Error: 401 {"type":"error","error":{"type":"authentication_error"}}', "other_error",
             "authentication_error"),
            ("API Error: 503", "capacity", None),
        ]
        for text, cls, raw in cases:
            with self.subTest(text=text):
                [g] = sigs(analyze(jsonl(init(), synthetic(text))))
                self.assertEqual((g["class"], g["raw_type"], g["rule"]), (cls, raw, "B5"))

    def test_successful_cli_result_after_synthetic_failure(self):
        s = analyze(jsonl(init(), assistant(), synthetic("API Error: 529 overloaded", error="server_error"),
                          result(subtype="success", is_error=False, text="API Error: 529 overloaded")))
        a = s["attempts"][0]
        self.assertEqual((a["cli_reported"], a["outcome"], a["cause"]), ("success", "error", "capacity"))

    def test_tier_c_for_old_logs(self):
        s = analyze(jsonl(init(), assistant("partial work"),
                          result(is_error=True, text="Claude AI usage limit reached|1767225600")))
        [g] = sigs(s)
        self.assertEqual((g["tier"], g["rule"], g["source"]), ("C", "C1/B1a", "result_text"))
        self.assertEqual(s["run"]["cause"], "account_limit")

    def test_subagent_limit(self):
        s = analyze(jsonl(init(), assistant(), synthetic("Weekly limit reached", parent="toolu_1"),
                          result(is_error=True, text="Weekly limit reached")))
        [g] = sigs(s)
        self.assertTrue(g["in_subagent"])
        self.assertEqual(s["run"]["cause"], "account_limit")


class ProvenanceGate(unittest.TestCase):
    def test_model_text_never_matches(self):
        objs = [assistant(t, msg_id=f"m{i}") for i, t in enumerate(LIMIT_TEXTS)]
        s = analyze(jsonl(init(), *objs, result(text=LIMIT_TEXTS[0])))
        self.assertEqual(sigs(s), [])
        self.assertEqual(s["run"]["status"], "success")

    def test_tool_user_stream_stderr_and_non_error_result(self):
        prompt = {"type": "user", "session_id": SID, "message": {"role": "user", "content": LIMIT_TEXTS[1]}}
        stream = {"type": "stream_event", "session_id": SID,
                  "event": {"delta": {"type": "text_delta", "text": LIMIT_TEXTS[0]}}}
        data = (jsonl(init(), prompt, stream, *(tool_result(t, is_error=True) for t in LIMIT_TEXTS))
                + LIMIT_TEXTS[0].encode() + b"\n" + jsonl(result(is_error=False, text=LIMIT_TEXTS[1])))
        s = analyze(data)
        self.assertEqual(sigs(s), [])
        self.assertEqual(s["attempts"][0]["counts"]["tool_errors"], len(LIMIT_TEXTS))

    def test_result_text_equal_to_model_text_is_suppressed(self):
        text = "Claude AI usage limit reached|1767225600"
        s = analyze(jsonl(init(), assistant(text), result(is_error=True, text=text)))
        self.assertEqual(sigs(s), [])
        self.assertEqual(s["run"]["cause"], "unknown")

    def test_synthetic_placeholder(self):
        s = analyze(jsonl(init(), synthetic("No response requested."), result()))
        self.assertEqual(sigs(s), [])
        self.assertEqual(issues(s)["synthetic_unclassified"], ("info", 1))


class InvocationBoundaries(unittest.TestCase):
    def test_lone_result_object(self):
        s = analyze(json.dumps(result(subtype="error_max_turns", is_error=True)).encode())
        a = s["attempts"][0]
        self.assertEqual((a["split_reason"], a["missing_init"], a["outcome"], a["cause"]),
                         ("first_line", True, "error", "max_turns"))

    def test_init_without_result_then_complete_invocation(self):
        s = analyze(jsonl(init(uuid="i1"), assistant(), init(uuid="i2"), assistant(msg_id="m2"), result()))
        got = [(a["split_reason"], a["outcome"], a["cause"]) for a in s["attempts"]]
        self.assertEqual(got, [("init", "incomplete", "interrupted"), ("init", "success", "none")])
        self.assertEqual((s["run"]["status"], s["run"]["attempt_count"]), ("success", 2))

    def test_streaming_input_continuations_inherit_init(self):
        s = analyze(jsonl(init(), assistant(), result(uuid="r1"), assistant(msg_id="m2"), result(uuid="r2"),
                          assistant(msg_id="m3"), result(uuid="r3")))
        got = [(a["split_reason"], a["missing_init"], a["cli_version"]) for a in s["attempts"]]
        self.assertEqual(got, [("init", False, "2.0.0"), ("continuation", False, "2.0.0"),
                               ("continuation", False, "2.0.0")])

    def test_trailing_rate_limit_event_is_merged(self):
        s = analyze(jsonl(init(), assistant(), result(), rate_limit("allowed_warning", "seven_day")))
        self.assertEqual(s["run"]["attempt_count"], 1)
        self.assertEqual(sigs(s)[0]["class"], "weekly_general")

    def test_session_change_splits(self):
        s = analyze(jsonl(init(), assistant(), assistant(msg_id="m2", session="sess-2"), result(session="sess-2")))
        got = [(a["split_reason"], a["session_id"], a["missing_init"]) for a in s["attempts"]]
        self.assertEqual(got, [("init", SID, False), ("session_change", "sess-2", True)])
        self.assertTrue(s["run"]["multiple_sessions"])

    def test_duplicate_lines_and_uuid_conflicts(self):
        r = result(usage=usage(1, 1, 1, 1))
        s = analyze(jsonl(init(), assistant(), r, r))
        self.assertEqual(s["run"]["attempt_count"], 1)
        self.assertEqual(s["run"]["usage"]["output_tokens"], 1)
        self.assertEqual(issues(s)["duplicate_line"], ("info", 1))
        s = analyze(jsonl(init(), assistant(uuid="dup"), assistant("other", uuid="dup", msg_id="m2"), result()))
        self.assertEqual(issues(s)["uuid_conflict"], ("warn", 1))
        self.assertEqual(s["attempts"][0]["counts"]["assistant_msgs"], 2)


class HeterogeneousValues(unittest.TestCase):
    def test_arbitrary_metadata_types(self):
        weird = [
            {"type": "system", "subtype": "init", "session_id": 12345, "model": ["x"], "claude_code_version": None,
             "permissionMode": {"a": 1}},
            {"type": "assistant", "message": "not-an-object", "session_id": None},
            {"type": "assistant", "message": {"id": 7, "model": 3.5, "content": {"text": "x"},
                                              "usage": {"input_tokens": True, "output_tokens": -1,
                                                        "cache_read_input_tokens": 2**64,
                                                        "cache_creation_input_tokens": "5"}}},
            {"type": "rate_limit_event", "rate_limit_info": "rejected"},
            {"type": "rate_limit_event", "rate_limit_info": {"status": ["rejected"]}},
            {"type": "user", "message": {"content": "plain string prompt"}},
            {"type": "result", "subtype": 42, "is_error": "yes", "duration_ms": True, "num_turns": -1,
             "total_cost_usd": "1.00", "usage": [], "modelUsage": ["bad"], "permission_denials": {},
             "session_id": "s" * 500},
            {"unrelated": True}, [1, 2], "string", 3, None,
            {"type": "brand_new_type", "payload": {"nested": [1, {"x": None}]}},
        ]
        data = jsonl(*weird) + b'{"type": "assistant", "x": NaN}\n' + b"[" * 100000 + b"\n" \
            + b'{"type": "user", "n": ' + b"9" * 5000 + b"}\n"
        s = analyze(data)
        a = s["attempts"][0]
        self.assertEqual((a["outcome"], a["cause"], a["result_subtype"], a["is_error"]),
                         ("error", "unknown", None, None))
        self.assertEqual((a["duration_ms"], a["num_turns"], a["cost_usd"], a["session_id"]),
                         (None, None, None, None))
        self.assertEqual(a["usage"]["basis"], None)
        found = issues(s)
        for kind in ("field_invalid", "non_object_json", "untyped_object", "unknown_type",
                     "nonstandard_constant", "malformed_json", "unknown_rl_status"):
            self.assertIn(kind, found)
        json.dumps(s, allow_nan=False, ensure_ascii=False).encode("utf-8")  # always serializable

    def test_lone_surrogates_and_nul_are_sanitized(self):
        data = b'{"type":"system","subtype":"init","session_id":"s","model":"bad\\ud800\\u0000name"}\n' \
            + jsonl(result(session="s"))
        a = analyze(data)["attempts"][0]
        self.assertEqual(a["init_model"], "bad�\x00name")
        json.dumps(a, ensure_ascii=False).encode("utf-8")

    def test_unknown_types_have_no_effect(self):
        extra = {"type": "telemetry_v9", "session_id": "other-session", "result": "Weekly limit reached"}
        plain = analyze(basic_log())
        mixed = analyze(basic_log().replace(b"\n", b"\n" + json.dumps(extra).encode() + b"\n", 1))
        self.assertEqual(issues(mixed), {"unknown_type": ("info", 1)})
        strip = lambda att: [{k: v for k, v in x.items() if k not in ("first_line", "last_line")} for x in att]
        self.assertEqual(strip(mixed["attempts"]), strip(plain["attempts"]))


class ReviewRegressions(unittest.TestCase):
    def test_ignored_lines_do_not_hide_truncation(self):
        init_line = jsonl(init())
        bad = init_line + b'{"type":"assistant","message":{\n'
        for tail in (b'{"type":"future_telemetry"}\n', init_line):
            with self.subTest(tail=tail):
                self.assertEqual(analyze(bad + tail)["run"]["cause"], "truncated")

    def test_model_overflow_preserves_tokens_and_real_model_names(self):
        model_usage = {"…": {"inputTokens": 9}}
        model_usage.update({f"模型{i:02}": {"inputTokens": 1} for i in range(34)})
        summary = analyze(jsonl(result(model_usage=model_usage)))
        by_model = summary["attempts"][0]["usage"]["by_model"]
        self.assertEqual(summary["run"]["usage"]["input_tokens"], 43)
        self.assertEqual(len(summary["run"]["models"]), 32)
        self.assertEqual(len(by_model), 33)
        self.assertEqual(len({row["model"] for row in by_model}), 33)
        self.assertEqual(next(row["input_tokens"] for row in by_model if row["model"] == "…"), 9)
        self.assertIn("model_overflow", issues(summary))

    """Findings from REVIEW.md (M1, M3, L3, L4, L5 and session inheritance)."""

    def test_model_names_colliding_after_truncation_are_merged(self):  # M1
        long = "m" * 130
        mu = {long + "1": {"inputTokens": 1, "outputTokens": 1, "costUSD": 0.25, "webSearchRequests": 1},
              long + "2": {"inputTokens": 2, "outputTokens": 3, "costUSD": 0.5}}
        s = analyze(jsonl(init(), result(model_usage=mu)))
        [row] = s["attempts"][0]["usage"]["by_model"]
        self.assertEqual(row["model"], "m" * 127 + "…")
        self.assertEqual((row["input_tokens"], row["output_tokens"], row["cache_read_tokens"],
                          row["web_search_requests"], row["cost_usd"]), (3, 4, None, 1, 0.75))
        self.assertEqual(s["attempts"][0]["usage"]["input_tokens"], 3)  # nothing dropped
        self.assertIn("field_invalid", issues(s))

    def test_model_names_colliding_after_surrogate_cleanup_are_merged(self):  # M1
        data = (b'{"type":"result","subtype":"success","is_error":false,"modelUsage":{'
                b'"m\\ud800":{"inputTokens":1},"m\\udc00":{"inputTokens":2}}}\n')
        s = analyze(data)
        [row] = s["attempts"][0]["usage"]["by_model"]
        self.assertEqual((row["model"], row["input_tokens"]), ("m�", 3))
        json.dumps(s, ensure_ascii=False).encode("utf-8")

    def test_distinct_model_names_keep_one_row_each(self):  # M1: no change for normal input
        mu = {"b": {"inputTokens": 1}, "a": {"inputTokens": 2}}
        s = analyze(jsonl(init(), result(model_usage=mu)))
        self.assertEqual([r["model"] for r in s["attempts"][0]["usage"]["by_model"]], ["a", "b"])
        self.assertNotIn("field_invalid", issues(s))

    def test_streaming_input_continuations_flag_cumulative_usage(self):  # M3
        s = analyze(jsonl(init(), assistant(), result(uuid="r1", cost=0.10),
                          assistant(msg_id="m2"), result(uuid="r2", cost=0.25),
                          assistant(msg_id="m3"), result(uuid="r3", cost=0.40)))
        self.assertEqual(issues(s)["cumulative_usage_possible"], ("warn", 2))
        first = {i["kind"]: i for i in s["run"]["issues"]}["cumulative_usage_possible"]["first_line"]
        self.assertEqual(first, 5)
        self.assertEqual(s["run"]["cost_usd"], 0.75)  # still the documented sum, but flagged
        # Separate invocations (each with its own init) are not flagged.
        s = analyze(jsonl(init(), result(uuid="r1"), init(uuid="i2"), result(uuid="r2")))
        self.assertNotIn("cumulative_usage_possible", issues(s))
        # A continuation without a usage/cost-bearing result is not flagged either.
        s = analyze(jsonl(init(), result(uuid="r1"), assistant(msg_id="m2"),
                          {"type": "result", "subtype": "success", "is_error": False, "session_id": SID}))
        self.assertNotIn("cumulative_usage_possible", issues(s))

    def test_signal_after_result_does_not_change_its_cause(self):  # L3
        s = analyze(jsonl(init(), assistant(),
                          result(subtype="error_during_execution", is_error=True, text="boom"),
                          rate_limit("rejected", "five_hour")))
        self.assertEqual(s["run"]["attempt_count"], 1)
        a = s["attempts"][0]
        self.assertEqual((a["outcome"], a["cause"]), ("error", "execution_error"))
        [g] = a["signals"]
        self.assertEqual((g["class"], g["status"], g["terminal"]), ("five_hour", "rejected", False))

    def test_signal_before_and_after_result_stays_terminal(self):  # L3: pre-result occurrence counts
        s = analyze(jsonl(init(), assistant(), rate_limit("rejected", "five_hour"),
                          result(subtype="error_during_execution", is_error=True, text="boom"),
                          rate_limit("rejected", "five_hour")))
        [g] = sigs(s)
        self.assertEqual((g["count"], g["terminal"], g["last_line"]), (2, True, 5))
        self.assertEqual(s["run"]["cause"], "account_limit")

    def test_system_lines_before_init_fold_into_the_init_attempt(self):  # L4
        hook = {"type": "system", "subtype": "hook_response", "session_id": SID}
        s = analyze(jsonl(hook) + basic_log())
        self.assertEqual(s["run"]["attempt_count"], 1)
        a = s["attempts"][0]
        self.assertEqual((a["split_reason"], a["first_line"], a["missing_init"], a["outcome"]),
                         ("init", 1, False, "success"))
        # A pre-init line from another session is not pulled into this invocation.
        other = {"type": "system", "subtype": "hook_response", "session_id": "elsewhere"}
        self.assertEqual(analyze(jsonl(other) + basic_log())["run"]["attempt_count"], 2)

    def test_raw_type_is_only_ever_a_type_token(self):  # L5
        s = analyze(jsonl(init(), synthetic("Something odd", error="CANARY secret diagnostic text")))
        [g] = sigs(s)
        self.assertEqual((g["class"], g["raw_type"]), ("other_error", None))
        self.assertIn("field_invalid", issues(s))
        [g] = sigs(analyze(jsonl(init(), synthetic('API Error: 400 {"error":{"type":"CANARY secret"}}'))))
        self.assertEqual((g["class"], g["raw_type"], g["http_status"]), ("other_error", None, 400))
        s = analyze(jsonl(init(), rate_limit("rejected", "free text window"), result()))
        [g] = sigs(s)
        self.assertEqual((g["class"], g["raw_type"]), ("account_unspecified", None))
        self.assertIn("field_invalid", issues(s))

    def test_continuation_after_session_change_does_not_inherit_older_init(self):
        s = analyze(jsonl(init(), assistant(), result(uuid="r1"),
                          assistant(msg_id="m2", session="sess-2"), result(session="sess-2", uuid="r2"),
                          assistant(msg_id="m3", session=None), result(session=None, uuid="r3")))
        got = [(a["split_reason"], a["session_id"], a["missing_init"], a["cli_version"]) for a in s["attempts"]]
        self.assertEqual(got, [("init", SID, False, "2.0.0"), ("session_change", "sess-2", True, None),
                               ("continuation", None, True, None)])


class Robustness(unittest.TestCase):
    """ARCHITECTURE P1/P2: truncation and corruption never crash the analyzer."""

    LOG = jsonl(init(), rate_limit("rejected", "five_hour"),
                synthetic("5-hour limit reached ∙ resets 3pm", error="rate_limit"),
                result(is_error=True, text="5-hour limit reached", uuid="r1"),
                init(uuid="i2"), assistant(usage=usage()),
                synthetic('API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}', error="server_error"),
                result(subtype="error_during_execution", is_error=True, uuid="r2"),
                init(uuid="i3"), assistant("done", msg_id="m3"),
                result(model_usage={"m": {"inputTokens": 1, "costUSD": 0.1}}, uuid="r3"))

    def _check(self, data: bytes, label: str) -> None:
        try:
            s = analyze(data)
        except InvalidInputError:
            return
        except Exception as e:  # pragma: no cover - only reached on a regression
            self.fail(f"{label}: {e!r}")
        json.dumps(s, allow_nan=False, ensure_ascii=False).encode("utf-8")

    def test_every_prefix(self):
        for n in range(len(self.LOG) + 1):
            self._check(self.LOG[:n], f"prefix {n}")

    def test_every_single_byte_corruption(self):
        for i in range(len(self.LOG)):
            for b in (b'"', b"\n"):
                self._check(self.LOG[:i] + b + self.LOG[i + 1:], f"byte {i} -> {b!r}")


if __name__ == "__main__":
    unittest.main()
