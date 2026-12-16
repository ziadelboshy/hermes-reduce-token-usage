"""Desktop RPC handlers: names, result shapes, writes, error path."""

import json

from conftest import events, settings
from reduce_token_usage.rtu import rpc
from test_analytics_formulas import base_calls, rule


def make(tmp_path):
    store = settings.Store(tmp_path / "root" / "settings.json")
    edir = tmp_path / "events"
    return rpc.Rpc(store, lambda: edir).handlers(), store, edir


def test_method_names(tmp_path):
    h, _s, _e = make(tmp_path)
    assert tuple(h) == rpc.METHODS


def test_report_shape(tmp_path):
    h, _s, _e = make(tmp_path)
    out = h["report"]({"days": 7}, session_id=None)
    assert out["ok"] is True
    for key in ("window", "rates", "totals", "base_context", "rules", "breakdowns", "chat_length", "legacy", "advice"):
        assert key in out
    assert len(out["advice"]) == len(out["rules"]) == 3
    assert {"rule", "mode", "events", "saved_eq", "saved_range", "weekly_projection", "weekly_range",
            "net_negative_events"} <= set(out["rules"][0])
    json.dumps(out)
    assert h["report"](None, session_id="x")["window"]["days"] == 14


def test_settings_get_preview_apply(tmp_path):
    h, store, _e = make(tmp_path)
    g = h["settings.get"]({}, session_id=None)
    assert g["ok"] and g["settings"] == settings.DEFAULTS and g["defaults"] == settings.DEFAULTS and g["problems"] == []
    p = h["settings.preview"]({"changes": {"rules.chat_length.mode": "enforce"}}, session_id=None)
    assert p["ok"] and p["diff"] and p["new_settings"]["rules"]["chat_length"]["mode"] == "enforce"
    assert not store.path.exists()
    a = h["settings.apply"]({"changes": {"rules.chat_length.mode": "enforce"}, "expect": p["digest"]}, session_id=None)
    assert a["ok"] and a["written"] is True and store.get()["rules"]["chat_length"]["mode"] == "enforce"
    again = h["settings.apply"]({"changes": {"rules.chat_length.mode": "enforce"}, "expect": p["digest"]}, session_id=None)
    assert again["ok"] and again["written"] is False


def test_error_path_returns_ok_false(tmp_path):
    h, store, _e = make(tmp_path)
    assert h["report"]({"days": 0}, session_id=None) == {"ok": False, "error": "days must be an integer from 1 to 90"}
    for name in ("settings.preview", "settings.apply"):
        out = h[name]({}, session_id=None)
        assert out["ok"] is False and "changes" in out["error"]
    bad = h["settings.apply"]({"changes": {"rules.big_read.colour": "red"}, "expect": "x"}, session_id=None)
    assert bad["ok"] is False and bad["errors"] and not store.path.exists()
    assert h["settings.preview"]("junk", session_id=None)["ok"] is False
    # the Desktop apply must carry the preview's digest; a wrong one writes nothing
    no_expect = h["settings.apply"]({"changes": {"rules.big_read.mode": "enforce"}}, session_id=None)
    assert no_expect["ok"] is False and "preview first" in no_expect["error"] and not store.path.exists()
    wrong = h["settings.apply"]({"changes": {"rules.big_read.mode": "enforce"}, "expect": "0" * 64}, session_id=None)
    assert wrong["ok"] is False and "since the review" in wrong["error"] and not store.path.exists()


def test_events_summary(tmp_path):
    h, _s, edir = make(tmp_path)
    empty = h["events.summary"]({}, session_id=None)
    assert empty["ok"] and empty["rows"] == 0 and empty["files"] == [] and empty["oldest_ts"] is None
    rows = base_calls() + [rule(10, sid="s1"), dict(rule(12, sid="s1", tcid="L"), source="cost-guard-v1")]
    for r in rows:
        events.append(edir, r)
    s = h["events.summary"]({}, session_id=None)
    assert s["rows"] == 6 and s["by_type"] == {"api_call": 4, "rule_event": 2} and s["legacy_rows"] == 1
    assert s["files"][0]["name"] == "events.jsonl" and s["total_bytes"] == s["files"][0]["bytes"] > 0
    assert s["oldest_ts"] < s["newest_ts"]
    json.dumps(s)


def test_register_uses_ctx_register_rpc(tmp_path):
    seen = {}

    class Ctx:
        def register_rpc(self, name, handler):
            seen[name] = handler

    rpc.register(Ctx(), settings.Store(tmp_path / "s.json"), lambda: tmp_path / "ev")
    assert set(seen) == set(rpc.METHODS)
    assert seen["settings.get"]({}, session_id="abc", extra=1)["ok"] is True


def test_non_finite_numbers_become_none():
    # the gateway rejects a whole RPC result holding NaN/Infinity (json.dumps allow_nan=False)
    def bad(params, *, session_id=None, **kw):
        return {"ok": True, "a": float("nan"), "b": [1.5, float("inf")], "c": {"d": -float("inf")}}
    out = rpc._safe(bad)({})
    assert out == {"ok": True, "a": None, "b": [1.5, None], "c": {"d": None}}
    json.dumps(out, allow_nan=False)
