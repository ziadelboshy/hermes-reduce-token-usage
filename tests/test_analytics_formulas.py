"""Analytics formulas against hand-computed fixtures (PLAN.md section 3; arithmetic in the comments).

Default rates: f_r = 0.1, f_w = 1.25, tau = 0.25 tokens/char, followup_rate p = 0.38.
"""

from datetime import datetime, timedelta, timezone

from conftest import settings
from reduce_token_usage.rtu import analytics

T0 = datetime(2026, 12, 10, tzinfo=timezone.utc)
NOW = "2026-12-13T00:00:00.000Z"


def ts(sec):
    return analytics._iso(T0 + timedelta(seconds=sec))


def call(sid, sec, inp, cr, cw, n=1, msgs=10, child=False):
    return {"v": 2, "ts": ts(sec), "type": "api_call", "session_id": sid, "tool_call_id": "",
            "api_call_count": n, "message_count": msgs, "input": inp, "output": 10, "cache_read": cr,
            "cache_write": cw, "is_child": child}


def rule(sec, rule_name="big_output", mode="observe", orig=10000, after=2000, sid="", tcid="c1",
         applied=False, action=None, **extra):
    row = {"v": 2, "ts": ts(sec), "type": "rule_event", "session_id": sid, "tool_call_id": tcid,
           "rule": rule_name, "mode": mode, "action": action or ("observed" if mode == "observe" else "summarized"),
           "orig_chars": orig, "after_chars": after, "applied": applied}
    row.update(extra)
    return row


def tool_result(sec, sid="s1", tcid="c1", tool="terminal", chars=500, lines=10):
    return {"v": 2, "ts": ts(sec), "type": "tool_result", "session_id": sid, "tool_call_id": tcid,
            "tool": tool, "chars": chars, "lines": lines}


def base_calls(cw2=400):
    # call1: P 1000, E 1000, w 1
    # call2: input 100, cr 1000, cw 400 -> P 1500, E 100+100+500 = 700 (cache written -> phi = f_w = 1.25)
    # call3: input 100, cr 1900, cw 0   -> P 2000, E 100+190 = 290, w = 0.145
    # call4: input 0,   cr 2000, cw 0   -> P 2000, E 200,           w = 0.1
    cr2 = 1000 if cw2 else 1400
    return [call("s1", 0, 1000, 0, 0, 1), call("s1", 20, 100, cr2, cw2, 2),
            call("s1", 30, 100, 1900, 0, 3), call("s1", 40, 0, 2000, 0, 4)]


def report(rows, **kw):
    return analytics.build_report(rows, kw.pop("cfg", settings.defaults()), days=kw.pop("days", 14), now=NOW, **kw)


def get_rule(rep, name):
    return next(r for r in rep["rules"] if r["rule"] == name)


def approx(a, b, tol=0.01):
    return abs(a - b) <= tol


def test_call_p_e_w():
    p, e, w = analytics.call_pew(call("s", 0, 100, 1000, 400), 0.1, 1.25)
    assert (p, e) == (1500, 700) and approx(w, 700 / 1500, 1e-9)
    assert analytics.call_pew(call("s", 0, 0, 0, 0), 0.1, 1.25) == (0, 0, 0)


def test_observe_saving_with_tool_call_id_join():
    # dT = 0.25 * (10000 - 2000) = 2000; later calls = call2..call4; phi = 1.25 (call2 wrote cache)
    # gross = 2000 * (1.25 + 0.145 + 0.1) = 2990
    # session E = [1000, 700, 290, 200] -> median (290 + 700) / 2 = 495; penalty = 0.38 * 495 = 188.1
    # point = 2990 - 188.1 = 2801.9; range [2801.9, 2990]
    rows = base_calls() + [rule(10, sid=""), tool_result(11)]  # rule row has no session: joined via c1
    r = get_rule(report(rows), "big_output")
    assert r["events"] == 1 and r["observed"] == 1 and r["applied"] == 0
    assert approx(r["tokens_removed"], 2000)
    assert approx(r["saved_eq"], 2801.9) and approx(r["saved_range"][0], 2801.9) and approx(r["saved_range"][1], 2990)
    assert r["net_negative_events"] == 0


def test_unjoined_rule_row_saves_nothing():
    # no tool_result row carries session s1 for c1: the session is unknown -> 0 saved, 0 charged
    r = get_rule(report(base_calls() + [rule(10, sid="")]), "big_output")
    assert r["events"] == 1 and r["saved_eq"] == 0 and r["saved_range"] == [0, 0]


def test_compaction_stops_later_calls():
    # compaction at t=35 (after call3): later = call2, call3 -> gross = 2000 * (1.25 + 0.145) = 2790
    # median E still over all 4 calls = 495 -> point = 2790 - 188.1 = 2601.9
    comp = {"v": 2, "ts": ts(35), "type": "compaction", "session_id": "s2", "tool_call_id": "",
            "old_session_id": "s1", "before_tokens": 2000, "after_tokens": 500}
    r = get_rule(report(base_calls() + [rule(10, sid="s1"), comp]), "big_output")
    assert approx(r["saved_eq"], 2601.9)


def test_phi_is_one_when_next_call_wrote_no_cache():
    # call2 = input 100, cr 1400, cw 0 -> P 1500, E 240; phi = 1
    # gross = 2000 * (1 + 0.145 + 0.1) = 2490; E = [1000, 240, 290, 200] -> median 265; penalty 100.7
    # point = 2389.3
    r = get_rule(report(base_calls(cw2=0) + [rule(10, sid="s1")]), "big_output")
    assert approx(r["saved_eq"], 2389.3)
    assert approx(r["saved_range"][1], 2490)


def test_enforce_penalty_uses_observed_followups():
    # enforce + applied: penalty = followups * median session E = 1 * 495 -> 2990 - 495 = 2495, range point
    fu = {"v": 2, "ts": ts(25), "type": "followup", "session_id": "s1", "tool_call_id": "c9",
          "rule": "big_output", "ref_tool_call_id": "c1"}
    rows = base_calls() + [rule(10, mode="enforce", sid="s1", applied=True), fu]
    r = get_rule(report(rows), "big_output")
    assert approx(r["saved_eq"], 2495) and r["saved_range"] == [r["saved_eq"], r["saved_eq"]]
    assert r["applied"] == 1 and r["followups"] == 1
    # no followup row: no penalty -> 2990
    r2 = get_rule(report(base_calls() + [rule(10, mode="enforce", sid="s1", applied=True)]), "big_output")
    assert approx(r2["saved_eq"], 2990)


def test_enforce_not_applied_saves_nothing():
    r = get_rule(report(base_calls() + [rule(10, mode="enforce", sid="s1", applied=False)]), "big_output")
    assert r["events"] == 1 and r["applied"] == 0 and r["saved_eq"] == 0


def test_negative_saving_is_kept():
    # dT = 0.25 * 100 = 25; gross = 25 * 1.495 = 37.375; point = 37.375 - 188.1 = -150.725
    r = get_rule(report(base_calls() + [rule(10, sid="s1", orig=1000, after=900)]), "big_output")
    assert approx(r["saved_eq"], -150.73) and r["net_negative_events"] == 1
    assert approx(r["saved_range"][1], 37.38)


def test_weekly_projection_scales_window_to_seven_days():
    # The log starts 3 days before NOW: data_days = max(7, 3) = 7, so weekly = saved for 7, 14 and 30 days
    # (a young log must not shrink as the window grows).
    rows = base_calls() + [rule(10, sid="s1")]
    for days in (7, 14, 30):
        rep = report(rows, days=days)
        r = get_rule(rep, "big_output")
        assert approx(r["weekly_projection"], 2801.9) and approx(r["weekly_range"][1], 2990)
        assert rep["window"]["data_days"] == 7
    # 20 days of data in a 30-day window: weekly = saved * 7 / 20; a 14-day window never sees the old row
    old = dict(base_calls()[0], ts=ts(-17 * 86400), session_id="old")
    r30 = report(rows + [old], days=30)
    assert approx(r30["window"]["data_days"], 20) and approx(get_rule(r30, "big_output")["weekly_projection"], 2801.9 * 7 / 20)
    assert report(rows + [old], days=14)["window"]["data_days"] == 7
    old10 = dict(old, ts=ts(-9 * 86400))  # 12 days before NOW: inside 14 days -> data_days 12
    assert approx(report(rows + [old10], days=14)["window"]["data_days"], 12)


def test_big_read_rule_and_skipped_full_output():
    # big_read observe on the same session: orig 40000 bytes, after 8000 -> dT 8000 -> gross 8000*1.495 = 11960
    # point = 11960 - 188.1 = 11771.9; skipped_full_output rows are counted apart, never as savings
    rows = base_calls() + [rule(10, rule_name="big_read", sid="s1", tcid="r1", orig=40000, after=8000,
                                path="C:\\work\\proj\\src\\big.py", orig_lines=1200),
                           rule(12, sid="s1", tcid="c2", action="skipped_full_output", orig=9000, after=9000)]
    rep = report(rows)
    br = get_rule(rep, "big_read")
    assert approx(br["saved_eq"], 11771.9)
    bo = get_rule(rep, "big_output")
    assert bo["events"] == 0 and bo["skipped_full_output"] == 1
    assert rep["breakdowns"]["big_read_top_paths"][0]["path"] == "src/big.py"
    assert rep["rules"][0]["rule"] == "big_read"  # ranked by weekly projection


def test_hermes_output_limits_match_the_hermes_source():
    # tools/file_tools.py _DEFAULT_MAX_READ_CHARS = 100_000; tools/results.py DEFAULT_MAX_BYTES = 50_000
    assert analytics.READ_FILE_MAX_CHARS == 100_000 and analytics.TERMINAL_MAX_CHARS == 50_000


def test_big_read_uses_the_real_tool_result_size():
    # observe row: orig 5,600,000 file bytes, after 8000; read_file really returned 100,000 chars
    # dT = 0.25 * (100000 - 8000) = 23000 (not 0.25 * 5,592,000); gross = 23000 * 1.495 = 34385
    rows = base_calls() + [rule(10, rule_name="big_read", sid="s1", tcid="r1", orig=5600000, after=8000,
                                path="C:\\p\\big.log", orig_lines=None),
                           tool_result(11, tcid="r1", tool="read_file", chars=100000)]
    br = get_rule(report(rows), "big_read")
    assert approx(br["tokens_removed"], 23000)
    assert approx(br["saved_range"][1], 34385)


def test_big_read_tool_result_must_match_session_and_call():
    # a tool_result for the same call id in ANOTHER session does not count: fall back to the cap
    rows = base_calls() + [rule(10, rule_name="big_read", sid="s1", tcid="r1", orig=5600000, after=8000),
                           tool_result(11, sid="other", tcid="r1", tool="read_file", chars=20000)]
    assert approx(get_rule(report(rows), "big_read")["tokens_removed"], 23000)  # capped at 100,000


def test_big_read_without_tool_result_is_capped_at_the_read_file_limit():
    rows = base_calls() + [rule(10, rule_name="big_read", sid="s1", tcid="r1", orig=5600000, after=8000)]
    assert approx(get_rule(report(rows), "big_read")["tokens_removed"], 23000)


def test_big_read_terminal_cat_is_capped_at_the_terminal_limit():
    # enforce clamp of a plain cat: the result row holds the CLAMPED size, so only its tool name is used;
    # removed = min(orig, 50,000) - after = 50000 - 8000 -> dT 10500
    rows = base_calls() + [rule(10, rule_name="big_read", mode="enforce", action="clamped", applied=True,
                                sid="s1", tcid="r1", orig=900000, after=8000),
                           tool_result(11, tcid="r1", tool="terminal", chars=8100)]
    assert approx(get_rule(report(rows), "big_read")["tokens_removed"], 10500)


def test_big_read_below_the_limit_keeps_file_bytes():
    rows = base_calls() + [rule(10, rule_name="big_read", sid="s1", tcid="r1", orig=40000, after=8000)]
    assert approx(get_rule(report(rows), "big_read")["tokens_removed"], 8000)


def test_in_place_compaction_is_not_a_continuation():
    # Hermes fires in-place compaction with old_session_id "" (agent/compaction_events.py _fire_for):
    # the session stays in the base pool. B = median(1000, 5000) = 3000 (was 1000 with s2 excluded).
    rows = [call("s1", 0, 1000, 0, 0), call("s2", 5, 5000, 0, 0),
            {"v": 2, "ts": ts(8), "type": "compaction", "session_id": "s2", "tool_call_id": "",
             "old_session_id": "", "before_tokens": 9000, "after_tokens": 3000}]
    assert report(rows)["chat_length"]["base_prompt_tokens"] == 3000
    # a real continuation (old id set, different) is still excluded
    rows[2] = dict(rows[2], old_session_id="s0")
    assert report(rows)["chat_length"]["base_prompt_tokens"] == 1000
