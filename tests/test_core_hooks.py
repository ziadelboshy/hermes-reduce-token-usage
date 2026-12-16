"""Hook glue: per-rule modes, applied/dedupe/followup rows, approval directive, malformed kwargs."""

import json
import os
import time
from pathlib import Path

from conftest import ROOT, FakeCtx, PKG, hooks, rules, settings
from fixtures import hook_kwargs as K

LINES200 = "".join(f"{i}|line\n" for i in range(1, 201))
BIG_OUT = "\n".join(f"\x1b[32mline {i}\x1b[0m " + "o" * 60 for i in range(400)) + "\nsk-SECRET123\nERROR done\n"


def _rule_rows(env, rule):
    return [r for r in env.rows("rule_event") if r["rule"] == rule]


# ------------------------------------------------------------------ registration

def test_register_wires_all_hooks_and_manifest_matches():
    ctx = FakeCtx()
    PKG.register(ctx)
    assert sorted(ctx.hooks) == sorted(hooks.HOOK_NAMES)
    manifest = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
    listed = [ln.strip()[2:] for ln in manifest.split("provides_hooks:")[1].splitlines() if ln.strip().startswith("- ")]
    assert sorted(listed) == sorted(hooks.HOOK_NAMES)
    assert "manifest_version: 2" in manifest and "name: reduce-token-usage" in manifest


# ------------------------------------------------------------------ big output

def test_big_output_observe_changes_nothing(env):
    out = env.cb["transform_terminal_output"](**K.transform_terminal_output("make build", BIG_OUT))
    assert out is None
    (row,) = _rule_rows(env, "big_output")
    assert row["mode"] == "observe" and row["action"] == "observed" and row["applied"] is False
    assert row["cmd_family"] == "make" and row["orig_lines"] == 402 and 0 < row["after_chars"] < row["orig_chars"]
    assert not env.spill_dir.exists()
    assert "command" not in row and "output" not in row


def test_big_output_off_does_nothing(env):
    env.set_rules(big_output={"mode": "off"})
    assert env.cb["transform_terminal_output"](**K.transform_terminal_output("make", BIG_OUT)) is None
    assert env.rows() == []


def test_big_output_enforce_summarizes_spills_redacted_and_marks_applied(env):
    env.set_rules(big_output={"mode": "enforce"})
    summary = env.cb["transform_terminal_output"](**K.transform_terminal_output("make build", BIG_OUT, "call-9"))
    assert summary.startswith(rules.SUMMARY_HEADER_PREFIX) and "ERROR done" in summary
    spill = env.spill_dir / "call-9.txt"
    assert str(spill) in summary
    text = spill.read_text(encoding="utf-8")
    assert "sk-SECRET123" not in text and "«redacted»" in text and "\x1b[" not in text
    assert env.ctx.redact_calls == [True]
    assert _rule_rows(env, "big_output") == []  # held until the final result is seen
    final = K.terminal_result(summary)
    assert env.cb["transform_tool_result"](**K.transform_tool_result("terminal", {"command": "make build"}, final,
                                                                       tool_call_id="call-9")) is None
    (row,) = _rule_rows(env, "big_output")
    assert row["action"] == "summarized" and row["applied"] is True and row["session_id"] == "sess-1"
    assert row["after_chars"] == len(summary)
    (tr,) = env.rows("tool_result")
    assert tr["tool"] == "terminal" and tr["chars"] == len(final) and tr["lines"] == summary.count("\n") + 1


def test_big_output_applied_false_when_another_plugin_won(env):
    env.set_rules(big_output={"mode": "enforce"})
    env.cb["transform_terminal_output"](**K.transform_terminal_output("make", BIG_OUT, "call-2"))
    env.cb["transform_tool_result"](**K.transform_tool_result("terminal", {}, K.terminal_result("other plugin"),
                                                              tool_call_id="call-2"))
    (row,) = _rule_rows(env, "big_output")
    assert row["applied"] is False


def test_big_output_cites_hermes_spill_instead_of_ours(env):
    env.set_rules(big_output={"mode": "enforce"})
    summary = env.cb["transform_terminal_output"](**K.transform_terminal_output("make", BIG_OUT, "call-3"))
    ours = env.spill_dir / "call-3.txt"
    assert ours.exists()
    hermes_path = str(env.tmp / "hermes-spill" / "out.log")
    new = env.cb["transform_tool_result"](**K.transform_tool_result(
        "terminal", {}, K.terminal_result(summary, full_output_path=hermes_path), tool_call_id="call-3"))
    obj = json.loads(new)
    assert hermes_path in obj["output"] and str(ours) not in obj["output"] and not ours.exists()
    assert _rule_rows(env, "big_output")[0]["applied"] is True


def test_big_output_full_output_tag_and_small_output(env):
    env.set_rules(big_output={"mode": "enforce"})
    assert env.cb["transform_terminal_output"](**K.transform_terminal_output("make # full-output", BIG_OUT)) is None
    assert env.cb["transform_terminal_output"](**K.transform_terminal_output("ls", "a\nb\n")) is None
    (row,) = _rule_rows(env, "big_output")
    assert row["action"] == "skipped_full_output" and row["applied"] is False


def test_big_output_without_redactor_fails_open(env):
    env.set_rules(big_output={"mode": "enforce"})
    env.plugin.ctx = object()
    assert env.cb["transform_terminal_output"](**K.transform_terminal_output("make", BIG_OUT)) is None
    assert not env.spill_dir.exists()


# ------------------------------------------------------------------ big read

def test_read_file_observe_logs_only(env):
    p = env.big_file()
    assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"})) is None
    (row,) = _rule_rows(env, "big_read")
    assert row["action"] == "observed" and row["mode"] == "observe" and row["orig_lines"] == 1000
    assert Path(row["path"]) == p and row["orig_chars"] == p.stat().st_size
    assert 0 < row["after_chars"] < row["orig_chars"]


def test_read_file_off_does_nothing(env):
    env.big_file()
    env.set_rules(big_read={"mode": "off"})
    assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"})) is None
    assert env.rows() == []


def test_read_file_enforce_clamp_and_note(env):
    env.big_file()
    env.set_rules(big_read={"mode": "enforce"})
    d = env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="r1"))
    assert d == {"action": "modify", "args": {"limit": 200}}
    res = K.read_file_result(LINES200, 1000)
    new = env.cb["transform_tool_result"](**K.transform_tool_result("read_file", {"path": "big.txt", "limit": 200},
                                                                      res, tool_call_id="r1"))
    content = json.loads(new)["content"]
    assert content.endswith("[reduce-token-usage: showed first 200 of 1000 lines; read more with offset/limit "
                            "or search first]")
    (row,) = _rule_rows(env, "big_read")
    assert row["action"] == "clamped" and row["applied"] is True and row["mode"] == "enforce"


def test_clamp_not_applied_when_args_were_not_modified(env):
    env.big_file()
    env.set_rules(big_read={"mode": "enforce"})
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="r1"))
    new = env.cb["transform_tool_result"](**K.transform_tool_result("read_file", {"path": "big.txt"},
                                                                      K.read_file_result("x", 1000), tool_call_id="r1"))
    assert new is None
    assert _rule_rows(env, "big_read")[0]["applied"] is False


def test_cat_enforce_clamp_rewrites_command_and_dedupes(env):
    env.big_file("my big.txt")
    env.set_rules(big_read={"mode": "enforce"}, big_output={"mode": "enforce"})
    d = env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": "cat 'my big.txt'"}, tool_call_id="c1"))
    assert d == {"action": "modify", "args": {"command": "head -n 200 -- 'my big.txt'"}}
    assert env.cb["transform_terminal_output"](**K.transform_terminal_output("x", BIG_OUT, "c1")) is None
    new = env.cb["transform_tool_result"](**K.transform_tool_result(
        "terminal", {"command": "head -n 200 -- 'my big.txt'"}, K.terminal_result(LINES200), tool_call_id="c1"))
    assert json.loads(new)["output"].endswith("of 1000 lines; read more with offset/limit or search first]")
    assert _rule_rows(env, "big_output") == []
    assert [r["applied"] for r in _rule_rows(env, "big_read")] == [True]


def test_cat_observe_dedupes_big_output(env):
    env.big_file()
    env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": "cat big.txt"}, tool_call_id="c7"))
    env.cb["transform_terminal_output"](**K.transform_terminal_output("cat big.txt", BIG_OUT, "c7"))
    assert len(_rule_rows(env, "big_read")) == 1 and _rule_rows(env, "big_output") == []


def test_block_action(env):
    env.big_file()
    env.set_rules(big_read={"mode": "enforce", "enforce_action": "block"})
    d = env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}))
    assert d["action"] == "block" and "1000 lines" in d["message"] and "search_files" in d["message"]
    (row,) = _rule_rows(env, "big_read")
    assert row["action"] == "blocked" and row["applied"] is True and row["after_chars"] == len(d["message"])


def test_allow_globs_small_files_ranges_and_non_text_skip(env):
    env.big_file()
    env.big_file("doc.pdf")
    (env.work / "small.txt").write_text("a\nb\n", encoding="utf-8")
    env.set_rules(big_read={"mode": "enforce", "allow_globs": ["*/big.txt"]})
    for args in ({"path": "big.txt"}, {"path": "small.txt"}, {"path": "doc.pdf"}, {"path": "missing.txt"},
                 {"path": str(env.work)}):
        assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", args)) is None
    env.set_rules(big_read={"mode": "enforce"})
    assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt", "offset": 300})) is None
    assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt", "limit": 50})) is None
    assert env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": "cat big.txt", "background": True})) is None
    assert env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": "cat 'big.txt"})) is None
    assert env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": "cat big.txt | grep x"})) is None
    assert env.rows() == []


def test_size_cap_treats_uncounted_file_as_big(env):
    p = env.work / "wide.txt"
    p.write_bytes(b"w" * 5000 + b"\n")  # 1 line, but over the count cap
    env.set_rules(big_read={"mode": "enforce", "max_count_bytes": 1000})
    d = env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "wide.txt"}, tool_call_id="w1"))
    assert d == {"action": "modify", "args": {"limit": 200}}
    new = env.cb["transform_tool_result"](**K.transform_tool_result("read_file", {"path": "wide.txt", "limit": 200},
                                                                      K.read_file_result(LINES200, 1), tool_call_id="w1"))
    assert "too big to count (5001 bytes)" in json.loads(new)["content"]
    assert _rule_rows(env, "big_read")[0]["orig_lines"] is None


def test_big_read_stays_out_on_remote_backends_and_network_drives(env, monkeypatch):
    env.big_file()
    env.set_rules(big_read={"mode": "enforce", "enforce_action": "block"})
    env.plugin._on_host = lambda: False  # terminal.backend docker/ssh/modal: the path is not a file here
    assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="r1")) is None
    assert _rule_rows(env, "big_read") == []
    env.plugin._on_host = None
    monkeypatch.setattr(hooks, "_DRIVE_CACHE", {"Z": (time.monotonic(), True)})
    if os.name == "nt":  # mapped drives exist only on Windows
        assert hooks._is_network_path("Z:\\share\\big.txt") and hooks._is_network_path("z:/x")
    assert not hooks._is_network_path("relative.txt")


def test_execute_code_script_calls_are_left_alone(env):
    # tools/code_execution_rpc.py: a script's tool calls carry session_id but no tool_call_id; their results go
    # to the script, not the model, so no rule acts on them, no note rides on them and nothing is counted
    env.big_file()
    env.set_rules(big_read={"mode": "enforce"}, big_output={"mode": "enforce", "min_chars": 10})
    assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="")) is None
    assert env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": "cat big.txt"}, tool_call_id="")) is None
    env.set_rules(big_read={"mode": "enforce", "enforce_action": "block"})
    assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="")) is None
    assert env.cb["transform_terminal_output"](command="make", output="x\n" * 500, tool_call_id="") is None
    env.set_rules(chat_length={"mode": "enforce", "warn_messages": 2, "cutoff_messages": 50})
    env.cb["post_api_request"](**K.post_api_request(session_id="sess-1", message_count=3))
    script = env.cb["transform_tool_result"](**K.transform_tool_result("read_file", {"path": "a"}, '{"content": "x"}',
                                                                        session_id="sess-1", tool_call_id=""))
    assert script is None  # the pending note is not swallowed by the script's result
    real = env.cb["transform_tool_result"](**K.transform_tool_result("read_file", {"path": "a"}, '{"content": "x"}',
                                                                      session_id="sess-1", tool_call_id="t9"))
    assert real and rules.level_marker("warn") in real
    assert _rule_rows(env, "big_read") == [] and _rule_rows(env, "big_output") == []
    assert [r for r in env.rows() if r.get("type") == "tool_result" and not r.get("tool_call_id")] == []
    # a script reading the clamped file again is no follow-up (its read never entered the chat)
    env.set_rules(big_read={"mode": "enforce"})
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="r7"))
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt", "offset": 200, "limit": 100},
                                              tool_call_id=""))
    assert env.rows("followup") == []
    # deeply nested JSON in a tool result is just "not JSON", never an exception inside the hook
    deep = "[" * 100_000 + "]" * 100_000
    env.cb["transform_tool_result"](**K.transform_tool_result("read_file", {"path": "a"}, "{\"x\": " + deep + "}",
                                                              session_id="sess-1", tool_call_id="t10"))
    assert rules._json_value(deep) == (False, None)


def test_clamp_note_never_lands_on_errors_or_short_results(env):
    env.big_file()
    env.set_rules(big_read={"mode": "enforce"})
    cases = [("e1", json.dumps({"error": "Permission denied: big.txt"})),
             ("e2", K.read_file_result("1|only one line\n", 1000)),
             ("e3", "plain text result")]
    for tcid, res in cases:
        d = env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id=tcid))
        out = env.cb["transform_tool_result"](**K.transform_tool_result(
            "read_file", {"path": "big.txt", **d["args"]}, res, tool_call_id=tcid))
        assert out is None, tcid
    assert [r["applied"] for r in _rule_rows(env, "big_read")] == [False, False, False]


def test_relative_cat_after_cd_in_session_is_skipped(env):
    env.big_file()
    (env.work / "sub").mkdir()
    env.set_rules(big_read={"mode": "enforce"})
    pre = env.cb["pre_tool_call"]
    assert pre(**K.pre_tool_call("terminal", {"command": "cd sub"}, tool_call_id="t0")) is None
    assert pre(**K.pre_tool_call("terminal", {"command": "cat big.txt"}, tool_call_id="t1")) is None
    # an absolute path or another session is still clamped
    d = pre(**K.pre_tool_call("terminal", {"command": f"cat '{(env.work / 'big.txt').as_posix()}'"}, tool_call_id="t2"))
    assert d and d["action"] == "modify"
    d = pre(**K.pre_tool_call("terminal", {"command": "cat big.txt"}, session_id="other", tool_call_id="t3"))
    assert d and d["action"] == "modify"


def test_unc_paths_are_never_touched(env, monkeypatch):
    env.set_rules(big_read={"mode": "enforce"})
    seen = []
    real_stat = hooks.os.stat

    def spy(path, *a, **k):
        seen.append(str(path))
        return real_stat(path, *a, **k)
    monkeypatch.setattr(hooks.os, "stat", spy)
    for raw in ("\\\\server\\share\\big.txt", "//server/share/big.txt"):
        assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": raw})) is None
        assert env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": f"cat '{raw}'"})) is None
    assert not [s for s in seen if "server" in s]
    assert env.rows() == []


def test_line_count_is_time_boxed(env, monkeypatch):
    env.big_file()
    monkeypatch.setattr(hooks, "COUNT_BUDGET_S", 0.0)
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}))
    (row,) = _rule_rows(env, "big_read")
    assert row["orig_lines"] is None  # gave up counting: treated as too big to count
    monkeypatch.setattr(hooks, "COUNT_BUDGET_S", 5.0)
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="c2"))
    assert _rule_rows(env, "big_read")[1]["orig_lines"] == 1000  # a timed-out count is not cached


def test_absolute_and_relative_resolution_without_cwd(env):
    p = env.big_file()
    env.ctx.cwd = ""
    assert env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"})) is None
    assert env.rows() == []
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": str(p)}))
    assert len(_rule_rows(env, "big_read")) == 1


# ------------------------------------------------------------------ follow-ups

def test_followups_logged_in_enforce_only(env):
    p = env.big_file()
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="o1"))
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt", "offset": 200, "limit": 100},
                                              tool_call_id="o2"))
    assert env.rows("followup") == []
    env.set_rules(big_read={"mode": "enforce"}, big_output={"mode": "enforce"})
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="e1"))
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": str(p), "offset": 201, "limit": 100},
                                              tool_call_id="e2"))
    env.cb["pre_tool_call"](**K.pre_tool_call("search_files", {"pattern": "x", "path": "big.txt"}, tool_call_id="e3"))
    env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": "grep -n foo big.txt"}, tool_call_id="e4"))
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "other.txt"}, tool_call_id="e5"))
    env.cb["pre_tool_call"](**K.pre_tool_call("terminal", {"command": "make"}, tool_call_id="t1"))
    summary = env.cb["transform_terminal_output"](**K.transform_terminal_output("make", BIG_OUT, "t1"))
    spill = str(env.spill_dir / "t1.txt")
    assert spill in summary
    env.cb["pre_tool_call"](**K.pre_tool_call("search_files", {"pattern": "ERROR", "path": spill}, tool_call_id="e6"))
    fu = env.rows("followup")
    assert [(r["tool_call_id"], r["rule"], r["ref_tool_call_id"]) for r in fu] == [
        ("e2", "big_read", "e1"), ("e3", "big_read", "e1"), ("e4", "big_read", "e1"), ("e6", "big_output", "t1")]


def test_followups_only_read_search_terminal_same_session_and_expire(env):
    p = env.big_file("big.py")
    env.set_rules(big_read={"mode": "enforce"})
    pre = env.cb["pre_tool_call"]
    pre(**K.pre_tool_call("read_file", {"path": "big.py"}, session_id="A", tool_call_id="c1"))
    pre(**K.pre_tool_call("patch", {"path": str(p), "old_string": "a", "new_string": "b"}, session_id="A",
                          tool_call_id="c2"))
    pre(**K.pre_tool_call("write_file", {"path": str(p), "content": "z"}, session_id="A", tool_call_id="c3"))
    pre(**K.pre_tool_call("read_file", {"path": str(p), "offset": 1, "limit": 50}, session_id="OTHER",
                          tool_call_id="c4"))
    pre(**K.pre_tool_call("read_file", {"path": str(p), "offset": 201, "limit": 50}, session_id="A",
                          tool_call_id="c5"))
    env.clock_value += hooks.FOLLOWUP_TTL_S + 1
    pre(**K.pre_tool_call("read_file", {"path": str(p), "offset": 401, "limit": 50}, session_id="A",
                          tool_call_id="c6"))
    assert [(r["session_id"], r["tool_call_id"]) for r in env.rows("followup")] == [("A", "c5")]


def test_followup_watch_dropped_on_compaction(env):
    p = env.big_file()
    env.set_rules(big_read={"mode": "enforce"})
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="c1"))
    env.cb["post_compaction"](**K.post_compaction(session_id="sess-2", old_session_id="sess-1"))
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": str(p), "offset": 201, "limit": 9},
                                              tool_call_id="c2"))
    assert env.rows("followup") == []


def test_spill_dir_pruned_by_age_and_size(env, monkeypatch):
    import os
    import time as _t
    env.set_rules(big_output={"mode": "enforce"})
    env.spill_dir.mkdir(parents=True)
    now = _t.time()
    old = env.spill_dir / "old.txt"
    old.write_text("o" * 10, encoding="utf-8")
    os.utime(old, (now - 25 * 3600, now - 25 * 3600))
    mid = env.spill_dir / "mid.txt"
    mid.write_text("m" * 5000, encoding="utf-8")
    os.utime(mid, (now - 3600, now - 3600))
    young = env.spill_dir / "young.txt"
    young.write_text("y" * 5000, encoding="utf-8")
    os.utime(young, (now - 60, now - 60))
    foreign = env.spill_dir / "keep.log"  # not ours: never touched, even when old
    foreign.write_text("k", encoding="utf-8")
    os.utime(foreign, (now - 99 * 3600, now - 99 * 3600))
    new_size = len(env.ctx.redact_text(rules.clean_output(BIG_OUT)).encode("utf-8"))
    monkeypatch.setattr(hooks, "SPILL_MAX_BYTES", new_size + 5000 + 100)  # new spill + young fit, mid does not
    env.cb["transform_terminal_output"](**K.transform_terminal_output("make", BIG_OUT, "p1"))
    names = sorted(x.name for x in env.spill_dir.iterdir())
    assert names == ["keep.log", "p1.txt", "young.txt"], names
    assert not old.exists() and not mid.exists() and foreign.exists()


def test_stale_pending_flushed_as_not_applied(env):
    env.big_file()
    env.set_rules(big_read={"mode": "enforce"})
    env.cb["pre_tool_call"](**K.pre_tool_call("read_file", {"path": "big.txt"}, tool_call_id="s1"))
    env.clock_value += 601
    env.cb["transform_tool_result"](**K.transform_tool_result("skill_view", {}, "text", tool_call_id="other"))
    (row,) = _rule_rows(env, "big_read")
    assert row["tool_call_id"] == "s1" and row["applied"] is False


# ------------------------------------------------------------------ chat length

def _hist(n, extra=None):
    h = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(n)]
    return h + (extra or [])


def test_chat_length_observe_logs_once_per_level(env):
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(119))) is None
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(125))) is None
    rows = _rule_rows(env, "chat_length")
    assert [(r["action"], r["level"], r["applied"]) for r in rows] == [("observed", "warn", False)]


def test_chat_length_enforce_once_per_level_and_restart_guard(env):
    env.set_rules(chat_length={"mode": "enforce"})
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(100))) is None
    r = env.cb["pre_llm_call"](**K.pre_llm_call(_hist(119)))
    assert r["context"].startswith(rules.level_marker("warn"))
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(121))) is None
    r = env.cb["pre_llm_call"](**K.pre_llm_call(_hist(149)))
    assert r["context"].startswith(rules.level_marker("cutoff"))
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(170))) is None
    assert [(x["action"], x["level"]) for x in _rule_rows(env, "chat_length")] == [("warned", "warn"),
                                                                                    ("cutoff", "cutoff")]
    # restart: fresh in-memory state, but the history carries the injected warn marker
    fresh = hooks.Plugin(env.ctx, settings_path=env.settings_path, events_dir=env.events_dir, profile="default",
                         in_child=lambda: False).callbacks()
    hist = _hist(125, [{"role": "user", "content": "go on\n\n" + rules.level_marker("warn") + " ..."}])
    assert fresh["pre_llm_call"](**K.pre_llm_call(hist)) is None


def test_chat_length_subagent_warnings_only(env):
    env.set_rules(chat_length={"mode": "off", "subagent_mode": "enforce"})
    a = env.cb["pre_llm_call"](**K.pre_llm_call(_hist(199), session_id="child", parent_session_id="sess-1"))
    b = env.cb["pre_llm_call"](**K.pre_llm_call(_hist(299), session_id="child", parent_session_id="sess-1"))
    c = env.cb["pre_llm_call"](**K.pre_llm_call(_hist(400), session_id="child", parent_session_id="sess-1"))
    assert a["context"].startswith(rules.level_marker("subagent_warn"))
    assert b["context"].startswith(rules.level_marker("subagent_warn2")) and c is None
    assert "stop" not in (a["context"] + b["context"]).lower()
    env.child = True  # in_delegated_child() path, no parent_session_id
    d = env.cb["pre_llm_call"](**K.pre_llm_call(_hist(400), session_id="child2"))
    assert "subagent_warn2" in d["context"] and "stop" not in d["context"].lower()
    assert all(r["action"] == "warned" for r in _rule_rows(env, "chat_length"))
    # the parent mode does not govern children, and vice versa
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(250), session_id="child3")) is not None
    env.child = False
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(130), session_id="parent")) is None


def test_chat_length_subagent_mode_defaults_to_observe(env):
    env.set_rules(chat_length={"mode": "enforce"})
    env.child = True
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(250), session_id="kid")) is None
    (row,) = _rule_rows(env, "chat_length")
    assert (row["level"], row["action"], row["applied"]) == ("subagent_warn", "observed", False)


# in-turn delivery (owner decision b): post_api_request crosses a level, the next tool result carries the note

def _api(env, sid, count, **kw):
    env.cb["post_api_request"](**K.post_api_request(session_id=sid, message_count=count, **kw))


def _tool(env, sid, result, tcid="x1", tool="terminal"):
    return env.cb["transform_tool_result"](**K.transform_tool_result(tool, {}, result, session_id=sid,
                                                                     tool_call_id=tcid))


def test_chat_length_in_turn_enforce_appends_to_next_tool_result_once(env):
    env.set_rules(chat_length={"mode": "enforce"})
    _api(env, "S", 100)
    assert _tool(env, "S", K.terminal_result("ok")) is None
    _api(env, "S", 125)
    assert _rule_rows(env, "chat_length") == []  # logged when delivered
    out = _tool(env, "other-session", K.terminal_result("ok"), "x2")
    assert out is None
    out = _tool(env, "S", K.terminal_result("ok"), "x3")
    obj = json.loads(out)
    assert obj["output"].startswith("ok\n\n" + rules.level_marker("warn")) and obj["exit_code"] == 0
    assert _tool(env, "S", K.terminal_result("ok"), "x4") is None
    _api(env, "S", 126)
    assert _tool(env, "S", "plain", "x5") is None
    # no double fire from the next user turn
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(127), session_id="S")) is None
    _api(env, "S", 150)
    out = _tool(env, "S", "plain text", "x6", tool="skill_view")
    assert out.startswith("plain text\n\n" + rules.level_marker("cutoff"))
    assert [(r["level"], r["action"], r["applied"], r["session_id"]) for r in _rule_rows(env, "chat_length")] == [
        ("warn", "warned", True, "S"), ("cutoff", "cutoff", True, "S")]


def test_chat_length_in_turn_observe_logs_once_and_changes_nothing(env):
    _api(env, "S", 125)
    _api(env, "S", 126)
    assert _tool(env, "S", K.terminal_result("ok")) is None
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(127), session_id="S")) is None
    assert [(r["level"], r["action"], r["applied"]) for r in _rule_rows(env, "chat_length")] == [
        ("warn", "observed", False)]


def test_chat_length_in_turn_subagent(env):
    env.set_rules(chat_length={"mode": "off", "subagent_mode": "enforce"})
    env.child = True
    _api(env, "kid", 150)
    assert _tool(env, "kid", K.terminal_result("ok")) is None  # parent levels never apply to children
    _api(env, "kid", 205)
    out = json.loads(_tool(env, "kid", K.terminal_result("ok"), "k2"))["output"]
    assert rules.level_marker("subagent_warn") in out and "keep going" in out.lower() and "stop" not in out.lower()
    env.set_rules(chat_length={"mode": "enforce", "subagent_mode": "off"})
    _api(env, "kid2", 400)
    assert _tool(env, "kid2", K.terminal_result("ok"), "k3") is None
    assert [r["level"] for r in _rule_rows(env, "chat_length")] == ["subagent_warn"]


def test_chat_length_pending_note_waits_for_a_safe_result_or_the_next_turn(env):
    env.set_rules(chat_length={"mode": "enforce"})
    _api(env, "S", 125)
    assert _tool(env, "S", "[1, 2]") is None  # JSON list: nowhere safe, keep waiting
    # the next turn delivers it (its own history count, 4, is far below any level)
    r = env.cb["pre_llm_call"](**K.pre_llm_call(_hist(3), session_id="S"))
    assert r["context"].startswith(rules.level_marker("warn"))
    assert _tool(env, "S", K.terminal_result("ok"), "x2") is None
    assert len(_rule_rows(env, "chat_length")) == 1


def test_chat_length_pending_dropped_when_mode_switched_off(env):
    env.set_rules(chat_length={"mode": "enforce"})
    _api(env, "S", 125)
    env.set_rules(chat_length={"mode": "observe"})
    assert _tool(env, "S", K.terminal_result("ok")) is None
    assert _rule_rows(env, "chat_length") == []


def test_chat_length_prompt_threshold_uses_last_api_call(env):
    env.set_rules(chat_length={"mode": "enforce", "prompt_token_threshold": 5000})
    assert env.cb["pre_llm_call"](**K.pre_llm_call(_hist(4))) is None
    env.cb["post_api_request"](**K.post_api_request())  # prompt = 100 + 5000 + 300
    r = env.cb["pre_llm_call"](**K.pre_llm_call(_hist(6)))
    assert r["context"].startswith(rules.level_marker("cutoff")) and "5400-token prompt" in r["context"]


# ------------------------------------------------------------------ settings approval (owner Q1)

def test_settings_tool_approval_only_for_apply_true(env):
    pre = env.cb["pre_tool_call"]
    d = pre(**K.pre_tool_call("token_usage_settings", {"changes": {"rules.big_read.mode": "enforce"}, "apply": True}))
    assert d == {"action": "approve", "rule_key": "reduce-token-usage-settings",
                 "message": 'Reduce Token Usage wants 1 settings change: rules.big_read.mode: "observe" -> "enforce"'}
    assert pre(**K.pre_tool_call("token_usage_settings", {"changes": {"rules.big_read.mode": "enforce"},
                                                          "apply": False})) is None
    assert pre(**K.pre_tool_call("token_usage_settings", {"changes": {"x": 1}})) is None
    # invalid keys: the tool would write nothing, so no prompt; the agent is told why
    d = pre(**K.pre_tool_call("token_usage_settings", {"changes": {"x": 1}, "apply": "true"}))
    assert d["action"] == "block" and "x: not a setting that can be changed" in d["message"]
    assert pre(**K.pre_tool_call("token_usage_settings", {"apply": True}))["action"] == "block"
    # nothing would change: no prompt either
    assert pre(**K.pre_tool_call("token_usage_settings", {"changes": {"rules.big_read.mode": "observe"},
                                                          "apply": True})) is None
    assert pre(**K.pre_tool_call("token_usage_report", {"apply": True})) is None


def test_settings_approval_parses_json_string_changes_like_hermes(env):
    # agent loop: pre_tool_call sees RAW args (agent/tool_executor.py _pre_tool_block); Hermes coerces the
    # JSON string to an object only afterwards (tools/calls.py handle_function_call -> coerce_tool_args)
    raw = json.dumps({"rules.big_read.mode": "enforce", "rules.big_read.enforce_action": "block"})
    d = env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings", {"changes": raw, "apply": True}))
    assert d["action"] == "approve"
    assert 'rules.big_read.mode: "observe" -> "enforce"' in d["message"]
    assert 'rules.big_read.enforce_action: "clamp" -> "block"' in d["message"]
    d = env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings", {"changes": "[1]", "apply": True}))
    assert d["action"] == "block" and "object" in d["message"]


def test_settings_approval_records_digest_for_the_session(env):
    changes = {"rules.big_read.mode": "enforce"}
    env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings", {"changes": json.dumps(changes), "apply": True},
                                              session_id="S1"))
    dg = env.plugin.store.digest([("rules.big_read.mode", "observe", "enforce")], None)  # the diff shown
    assert not env.plugin.store.approvals.consume("S1", settings.change_digest(changes))
    assert not env.plugin.store.approvals.consume("S2", dg)
    assert env.plugin.store.approvals.consume("S1", dg)


def test_settings_approval_next_apply_call_discards_the_pending_one(env):
    # a declined prompt leaves its digest behind; the next apply call (here a no-op, so no prompt) drops it
    env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings",
                                              {"changes": {"rules.big_read.mode": "enforce"}, "apply": True},
                                              session_id="S1"))
    d = env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings",
                                                  {"changes": {"rules.big_read.mode": "observe"}, "apply": True},
                                                  session_id="S1"))
    assert d is None
    assert not env.plugin.store.approvals.consume(
        "S1", env.plugin.store.digest([("rules.big_read.mode", "observe", "enforce")], None))


def test_settings_approval_shows_list_items_in_full_ascii_escaped(env):
    changes = {"rules.big_read.allow_globs": ["*.md\u201d, \u201c*.txt", "**"]}
    d = env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings", {"changes": changes, "apply": True}))
    msg = d["message"]
    assert d["action"] == "approve" and msg.startswith("Reduce Token Usage wants 1 settings change:")
    assert '\\u201d' in msg and '\u201d' not in msg and '"**"' in msg and "add [" in msg


def test_settings_approval_lists_modes_first_and_counts(env):
    changes = {"rules.big_read.allow_globs": ["*.lock"],
               "rules.big_output.mode": "off", "rules.big_read.mode": "off", "rules.chat_length.mode": "off"}
    d = env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings", {"changes": changes, "apply": True}))
    msg = d["message"]
    assert d["action"] == "approve" and len(msg) <= hooks.APPROVAL_MAX_CHARS and not msg.endswith("...")
    assert msg.startswith("Reduce Token Usage wants 4 settings changes:")
    for key in ("rules.big_output.mode", "rules.big_read.mode", "rules.chat_length.mode"):
        assert f'{key}: "observe" -> "off"' in msg
        assert msg.index(key) < msg.index("allow_globs")


def test_settings_approval_long_list_or_many_keys_is_blocked(env):
    globs = {"rules.big_read.allow_globs": [f"**/some/long/harmless/glob/number/{i:03d}/*.lock" for i in range(40)]}
    d = env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings", {"changes": globs, "apply": True}))
    assert d["action"] == "block" and "settings page" in d["message"]
    five = {f"rules.chat_length.{k}": 7 for k in ("warn_messages", "cutoff_messages", "subagent_warn_messages",
                                                   "subagent_second_warn_messages")}
    five["rules.big_read.clamp_lines"] = 50
    d = env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings", {"changes": five, "apply": True}))
    assert d["action"] == "block" and "Split it into smaller calls" in d["message"]


def test_settings_approval_too_long_is_blocked_not_truncated(env):
    cur = settings.defaults()
    changes = {}
    for rule, keys in cur["rules"].items():
        for k, v in keys.items():
            if isinstance(v, int) and not isinstance(v, bool):
                changes[f"rules.{rule}.{k}"] = v + 1
    changes["rules.big_read.allow_globs"] = [f"**/a/very/long/glob/that/goes/on/and/on/{i}/*.lock" for i in range(5)]
    for k in ("cache_read", "cache_write", "tokens_per_char", "followup_rate"):
        changes[f"rates.{k}"] = 0.5
    msg_len = len(hooks.approval_text(settings.change_items(cur, changes)[1]))
    assert msg_len > hooks.APPROVAL_MAX_CHARS  # the case under test
    d = env.cb["pre_tool_call"](**K.pre_tool_call("token_usage_settings", {"changes": changes, "apply": True},
                                                  session_id="S9"))
    assert d["action"] == "block" and "Split it into smaller calls" in d["message"]
    assert not env.plugin.store.approvals.consume("S9", env.plugin.store.digest(settings.change_items(cur, changes)[1], None))


def test_settings_tool_approval_fails_closed_on_error(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(env.plugin, "_settings_approval", boom)
    cb = env.plugin.callbacks()["pre_tool_call"]
    d = cb(**K.pre_tool_call("token_usage_settings", {"apply": True}))
    assert d["action"] == "approve" and d["rule_key"] == "reduce-token-usage-settings"
    assert cb(**K.pre_tool_call("token_usage_settings", {"apply": False})) is None


# ------------------------------------------------------------------ measurement rows

def test_api_call_compaction_and_tool_result_rows(env):
    env.cb["pre_llm_call"](**K.pre_llm_call(_hist(3), session_id="kid", parent_session_id="sess-1"))
    assert env.cb["post_api_request"](**K.post_api_request(session_id="kid")) is None
    assert env.cb["post_api_request"](**K.post_api_request(session_id="sess-1", usage_value=None)) is None
    assert env.cb["post_compaction"](**K.post_compaction()) is None
    assert env.cb["transform_tool_result"](**K.transform_tool_result("skill_view", {"name": "x"}, "a\nb\nc")) is None
    api = env.rows("api_call")
    assert api[0]["input"] == 100 and api[0]["output"] == 20 and api[0]["cache_read"] == 5000
    assert api[0]["cache_write"] == 300 and api[0]["is_child"] is True and api[0]["model"] == "m-1"
    assert api[0]["provider"] == "prov-1" and api[0]["api_call_count"] == 3 and api[0]["message_count"] == 40
    assert api[1]["is_child"] is False and api[1]["input"] == 0
    (comp,) = env.rows("compaction")
    assert (comp["session_id"], comp["old_session_id"], comp["before_tokens"], comp["after_tokens"]) == (
        "sess-2", "sess-1", 180000, 30000)
    (tr,) = env.rows("tool_result")
    assert (tr["tool"], tr["chars"], tr["lines"], tr["session_id"]) == ("skill_view", 5, 3, "sess-1")
    for r in env.rows():
        assert r["v"] == 2 and r["profile"] == "default"


# ------------------------------------------------------------------ robustness

def test_malformed_kwargs_return_none_and_log_nothing(env, logcap):
    env.set_rules(big_output={"mode": "enforce"}, big_read={"mode": "enforce"}, chat_length={"mode": "enforce"})
    for name, variants in K.MALFORMED.items():
        for kw in variants:
            assert env.cb[name](**kw) is None, (name, kw)
    assert logcap.records == []
    assert env.rows() == []


def test_internal_errors_return_none(env, monkeypatch, logcap):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(env.plugin.store, "get", boom)
    cb = env.plugin.callbacks()
    calls = {
        "pre_tool_call": K.pre_tool_call("read_file", {"path": "x"}),
        "transform_tool_result": K.transform_tool_result("terminal", {}, "x"),
        "transform_terminal_output": K.transform_terminal_output("ls", "x" * 9000),
        "pre_llm_call": K.pre_llm_call(_hist(3)),
        "post_api_request": K.post_api_request(),
        "post_compaction": K.post_compaction(),
    }
    for name, kw in calls.items():
        assert cb[name](**kw) is None, name
    assert logcap.records and all(r.levelname == "DEBUG" for r in logcap.records)
