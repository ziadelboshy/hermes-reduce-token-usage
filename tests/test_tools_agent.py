"""Agent tools: schemas, report handler, two-step settings tool; registration of tools, skill and RPCs."""

import json
import re

from conftest import PKG, ROOT, events, hooks, settings
from reduce_token_usage.rtu import tools
from test_analytics_formulas import base_calls, rule


class RegCtx:
    def __init__(self):
        self.hooks, self.tools, self.skills, self.rpcs = {}, {}, {}, {}

    def register_hook(self, name, cb, **_):
        self.hooks[name] = cb

    def register_tool(self, name, toolset, schema, handler, **kw):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kw}

    def register_skill(self, name, path, description=""):
        assert path.exists()
        self.skills[name] = (path, description)

    def register_rpc(self, name, handler):
        self.rpcs[name] = handler


def make(tmp_path):
    store = settings.Store(tmp_path / "root" / "settings.json")
    edir = tmp_path / "events"
    return tools.Tools(store, lambda: edir), store, edir


def approve(store, args, session_id="sess-1"):
    """Run the real pre_tool_call hook on the same store, as register() wires it."""
    plugin = hooks.Plugin(None, settings_path=store.path, events_dir=store.path.parent / "ev", profile="default",
                          in_child=lambda: False)
    plugin.store = store
    return plugin.callbacks()["pre_tool_call"](tool_name="token_usage_settings", args=dict(args),
                                               session_id=session_id, tool_call_id="c1")


def test_schemas_are_small_and_well_formed():
    for schema in (tools.REPORT_SCHEMA, tools.SETTINGS_SCHEMA):
        assert len(json.dumps(schema)) < 900
        assert schema["parameters"]["type"] == "object"
        assert len(schema["description"]) < 300
    assert tools.REPORT_SCHEMA["parameters"]["properties"]["days"]["maximum"] == 90
    assert tools.SETTINGS_SCHEMA["parameters"]["required"] == ["apply"]


def test_report_tool_summary_and_full(tmp_path):
    t, _store, edir = make(tmp_path)
    out = json.loads(t.report({}))
    assert out["ok"] and [r["rule"] for r in out["rules"]] and len(out["rules"]) == 3
    assert all("no events" in r["advice"] for r in out["rules"])
    # put real rows in the log: observe big_output (point 2801.9 per the formula test) -> positive at low end
    for r in base_calls() + [rule(10, sid="s1")]:
        r = dict(r, ts=r["ts"].replace("2026-12-10", _today()))
        events.append(edir, r)
    out = json.loads(t.report({"days": 7}))
    bo = next(r for r in out["rules"] if r["rule"] == "big_output")
    assert bo["events"] == 1 and "worth trying" in bo["advice"] and "net-negative in 0 of 1" in bo["advice"]
    full = json.loads(t.report({"days": 7, "detail": "full"}))
    assert full["ok"] and "breakdowns" in full and len(full["advice"]) == 3


def _today():
    # yesterday's date: rows at 00:00:00..00:00:40 UTC yesterday are inside a 7-day window ending now and
    # never in the future (today's date failed when the test ran in the first 40 s after midnight UTC)
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")


def test_report_tool_bad_args_return_json_errors(tmp_path):
    t, _s, _e = make(tmp_path)
    for args in ({"days": 0}, {"days": 91}, {"days": "7"}, {"detail": "everything"}):
        out = json.loads(t.report(args))
        assert out["ok"] is False and out["error"]


def test_settings_preview_writes_nothing(tmp_path):
    t, store, _e = make(tmp_path)
    out = json.loads(t.change_settings({"changes": {"rules.big_read.mode": "enforce"}, "apply": False}))
    assert out["ok"] and out["diff"] == ['rules.big_read.mode: "observe" -> "enforce"']
    assert out["settings"]["rules"]["big_read"]["mode"] == "observe"
    assert not store.path.exists()
    view = json.loads(t.change_settings({"apply": False}))
    assert view["ok"] and view["diff"] == [] and view["settings"]["version"] == 1


def test_settings_apply_writes(tmp_path):
    t, store, _e = make(tmp_path)
    args = {"changes": {"rules": {"big_output": {"mode": "enforce"}}}, "apply": True}
    assert approve(store, args)["action"] == "approve"
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["ok"] and out["written"] is True
    assert json.loads(store.path.read_text(encoding="utf-8"))["rules"]["big_output"]["mode"] == "enforce"
    # a stringly "true" also applies (same helper as the approval hook)
    args = {"changes": {"rules.big_read.mode": "off"}, "apply": "true"}
    approve(store, args)
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["written"] is True and store.get()["rules"]["big_read"]["mode"] == "off"


def test_settings_apply_refused_without_matching_approval(tmp_path):
    t, store, _e = make(tmp_path)
    args = {"changes": {"rules.big_read.mode": "enforce"}, "apply": True}
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["ok"] is False and "approv" in out["error"] and not store.path.exists()
    # approved one change, then a different one arrives: refused, nothing written
    approve(store, {"changes": {"rules.big_read.mode": "off"}, "apply": True})
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["ok"] is False and not store.path.exists()
    # approval in another session does not count
    approve(store, args, session_id="other")
    assert json.loads(t.change_settings(args, session_id="sess-1"))["ok"] is False
    # one approval = one write
    approve(store, args)
    assert json.loads(t.change_settings(args, session_id="sess-1"))["written"] is True
    args2 = {"changes": {"rules.big_read.mode": "observe"}, "apply": True}
    assert json.loads(t.change_settings(args2, session_id="sess-1"))["ok"] is False
    assert store.get()["rules"]["big_read"]["mode"] == "enforce"


def test_settings_apply_refused_when_settings_changed_since_the_prompt(tmp_path):
    # security re-review M-A: the prompt omits a key that is a no-op at prompt time; the settings change before
    # the tool runs; the tool's diff now has a key the user never saw -> refused, nothing written
    t, store, _e = make(tmp_path)
    args = {"changes": {"rules.big_read.mode": "enforce", "rules.chat_length.mode": "observe"}, "apply": True}
    d = approve(store, args)
    assert d["action"] == "approve" and "chat_length" not in d["message"]
    data = settings.defaults()
    data["rules"]["chat_length"]["mode"] = "enforce"  # e.g. a Desktop click while the prompt is open
    store.save(data)
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["ok"] is False and "changed since the prompt" in out["error"]
    cur = store.load_for_write()
    assert cur["rules"]["chat_length"]["mode"] == "enforce" and cur["rules"]["big_read"]["mode"] == "observe"


def test_settings_apply_refused_on_read_error_never_writes_defaults(tmp_path, monkeypatch):
    t, store, _e = make(tmp_path)
    data = settings.defaults()
    data["rules"]["big_output"]["min_chars"] = 12345
    store.save(data)
    args = {"changes": {"rules.big_read.mode": "enforce"}, "apply": True}
    approve(store, args)

    def locked():
        raise PermissionError("locked")
    monkeypatch.setattr(store, "load_for_write", locked)
    out = json.loads(t.change_settings(args, session_id="sess-1"))
    assert out["ok"] is False and "could not be read" in out["error"]
    assert settings.Store(store.path).load_for_write()["rules"]["big_output"]["min_chars"] == 12345


def test_settings_json_string_changes_prompt_matches_what_is_written(tmp_path):
    # probe2 P1: the hook sees the raw JSON string, the tool the coerced object; both must agree
    t, store, _e = make(tmp_path)
    changes = {"rules.big_read.mode": "enforce", "rules.big_read.enforce_action": "block"}
    d = approve(store, {"changes": json.dumps(changes), "apply": True})
    assert 'rules.big_read.mode: "observe" -> "enforce"' in d["message"]
    out = json.loads(t.change_settings({"changes": changes, "apply": True}, session_id="sess-1"))
    assert out["written"] is True and out["diff"] == ['rules.big_read.mode: "observe" -> "enforce"',
                                                      'rules.big_read.enforce_action: "clamp" -> "block"']
    # a tool that still receives the string (no coercion) behaves the same
    d = approve(store, {"changes": json.dumps({"rules.big_read.mode": "off"}), "apply": True})
    out = json.loads(t.change_settings({"changes": json.dumps({"rules.big_read.mode": "off"}), "apply": True},
                                       session_id="sess-1"))
    assert out["written"] is True and store.get()["rules"]["big_read"]["mode"] == "off"


def test_settings_apply_without_a_change_needs_no_approval(tmp_path):
    t, store, _e = make(tmp_path)
    out = json.loads(t.change_settings({"changes": {"rules.big_read.mode": "observe"}, "apply": True}))
    assert out["ok"] is True and out["written"] is False and not store.path.exists()


def test_settings_unknown_key_rejected_and_nothing_written(tmp_path):
    t, store, _e = make(tmp_path)
    out = json.loads(t.change_settings({"changes": {"rules.big_read.mode": "enforce", "rules.nope": 1},
                                        "apply": True}, session_id="sess-1"))
    assert out["ok"] is False and "rules.nope: not a setting that can be changed" in out["error"]
    assert not store.path.exists()
    out = json.loads(t.change_settings({"changes": {"rules.big_read.mode": "loud"}, "apply": False}))
    assert out["ok"] is False and out["errors"]
    out = json.loads(t.change_settings({"changes": "x", "apply": False}))
    assert out["ok"] is False
    assert json.loads(t.change_settings(None))["ok"] is False


def test_register_wires_tools_skill_and_rpcs():
    ctx = RegCtx()
    PKG.register(ctx)
    assert set(ctx.tools) == {"token_usage_report", "token_usage_settings"}
    assert all(v["toolset"] == "reduce_token_usage" for v in ctx.tools.values())
    assert set(ctx.skills) == {"guide"}
    assert set(ctx.rpcs) == {"report", "settings.get", "settings.preview", "settings.apply", "events.summary"}
    assert "pre_tool_call" in ctx.hooks


def test_register_without_rpc_support_keeps_the_rest():
    ctx = RegCtx()
    ctx.register_rpc = None
    PKG.register(ctx)
    assert len(ctx.tools) == 2 and ctx.skills and ctx.hooks


def test_manifest_lists_tools():
    text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
    assert "  - token_usage_report" in text and "  - token_usage_settings" in text


def test_skill_frontmatter_parses():
    raw = (ROOT / "skills" / "guide" / "SKILL.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert raw.startswith("---\n")
    head, body = raw[4:].split("\n---\n", 1)
    try:
        import yaml
        fm = yaml.safe_load(head)
    except ImportError:  # pragma: no cover
        fm = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line and not line.startswith(" "))
        fm["description"] = fm["description"].strip('"')
    assert fm["name"] == "guide"
    assert len(fm["description"]) <= 60 and fm["description"].endswith(".")
    assert body.strip() and len(raw.splitlines()) < 80
    assert not re.search(r"\w\|\w", raw)  # no pipe-separated choice lists (skills_guard)


def test_chat_length_advice_pluralises_and_drops_a_zero_count():
    r = {"rule": "chat_length", "mode": "observe", "events": 1, "weekly_projection": 87398.0,
         "weekly_range": [87398.0, 87398.0], "net_negative_events": 0, "followups": 0}
    a = tools.advice(r, 14)
    assert "over 1 long session." in a and "not worth it" not in a
    a2 = tools.advice(dict(r, events=3, net_negative_events=2), 14)
    assert "over 3 long sessions; restart not worth it in 2." in a2
    assert "over 1 session)" in tools.advice(dict(r, weekly_projection=-5.0), 14)
