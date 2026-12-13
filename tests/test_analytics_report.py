"""Report sections: chat length, window filter, legacy rows, totals/breakdowns, CLI = build_report."""

import json
import subprocess
import sys

from conftest import ROOT, events, settings
from reduce_token_usage.rtu import analytics
from test_analytics_formulas import NOW, approx, base_calls, call, get_rule, report, rule, tool_result, ts


def chat_rows():
    # Session L (parent): first call P 10000 (E 10000); k0 = call with message_count 150 (P 100000)
    #   later calls (cache reads only, w = 0.1): P 110000, 120000, 130000
    # Session S (parent): one call P 20000.  Session K (child): first call P 50000 (excluded from B).
    # B = median(10000, 20000) = 15000; E_B = 15000; H = 3000; restart = 15000 + 3000 * 1.25 = 18750
    # P_fresh = 15000 + 3000 + (P_c - 100000) -> 28000, 38000, 48000
    # gross = (110000-28000)*0.1 + (120000-38000)*0.1 + (130000-48000)*0.1 = 8200 * 3 = 24600
    # saved = 24600 - 18750 = 5850
    return [call("L", 0, 10000, 0, 0, msgs=10), call("L", 10, 0, 100000, 0, msgs=150),
            call("L", 20, 0, 110000, 0, msgs=152), call("L", 30, 0, 120000, 0, msgs=154),
            call("L", 40, 0, 130000, 0, msgs=156),
            call("S", 5, 20000, 0, 0, msgs=5),
            call("K", 7, 50000, 0, 0, msgs=210, child=True)]


def test_chat_length_formula():
    rep = report(chat_rows())
    ch = rep["chat_length"]
    assert ch["base_prompt_tokens"] == 15000 and ch["restart_cost_eq"] == 18750
    assert approx(ch["saved_eq"], 5850)
    assert ch["sessions_over_warn"] == 1 and ch["sessions_over_cutoff"] == 1
    assert ch["subagent_sessions_over_warn"] == 1 and ch["net_negative_sessions"] == 0
    r = get_rule(rep, "chat_length")
    assert approx(r["saved_eq"], 5850) and approx(r["weekly_projection"], 5850)
    # base context = median first-call P over ALL sessions (10000, 20000, 50000) = 20000
    assert rep["base_context"]["median_first_call_prompt_tokens"] == 20000


def test_chat_length_negative_and_ended_sessions():
    # Drop the last call: gross = 16400 -> saved = 16400 - 18750 = -2350 ("restart not worth it")
    rows = chat_rows()[:4] + chat_rows()[5:]
    ch = report(rows)["chat_length"]
    assert approx(ch["saved_eq"], -2350) and ch["net_negative_sessions"] == 1
    # cutoff reached on the last call: the chat ended anyway -> counted, saving 0
    rows2 = [call("L", 0, 10000, 0, 0, msgs=10), call("L", 10, 0, 100000, 0, msgs=150), call("S", 5, 20000, 0, 0)]
    ch2 = report(rows2)["chat_length"]
    assert ch2["ended_at_cutoff"] == 1 and ch2["saved_eq"] == 0


def test_chat_length_cutoff_from_rule_row():
    # message_count missing: k0 = first call at/after the chat_length cutoff row (t=10)
    rows = [dict(c, message_count=None) for c in chat_rows()]
    rows.append({"v": 2, "ts": ts(9), "type": "rule_event", "session_id": "L", "tool_call_id": "",
                 "rule": "chat_length", "mode": "enforce", "action": "cutoff", "level": "cutoff",
                 "after_chars": 300, "applied": True})
    ch = report(rows)["chat_length"]
    assert approx(ch["saved_eq"], 5850) and ch["applied_notes"] == 1


def test_window_filter_and_totals():
    old = call("old", -20 * 86400, 5000, 0, 0)  # 20 days before T0 -> outside the 14-day window
    rows = base_calls() + [old, call("kid", 50, 100, 0, 0, child=True)]
    rep = report(rows)
    t = rep["totals"]
    # P = 1000 + 1500 + 2000 + 2000 + 100 = 6600; E = 1000 + 700 + 290 + 200 + 100 = 2290
    assert t["api_calls"] == 5 and t["sessions"] == 2 and t["child_sessions"] == 1
    assert t["prompt_tokens"] == 6600 and t["token_eq"] == 2290
    assert rep["window"]["days"] == 14 and rep["window"]["rows"] == 5
    assert report(rows, days=30)["totals"]["api_calls"] == 6
    assert rep["breakdowns"]["top_sessions"][0]["session_id"] == "s1"


def test_legacy_rows_never_mixed_into_savings():
    leg = dict(rule(10, sid="s1", tcid="L1", orig=10000, after=0), source="cost-guard-v1")
    rep = report(base_calls() + [leg])
    assert get_rule(rep, "big_output")["events"] == 0
    assert rep["legacy"]["rows"] == 1 and rep["legacy"]["rule_events_by_rule"] == {"big_output": 1}
    assert rep["legacy"]["est_tokens_removed"] == 2500  # 0.25 * 10000
    assert rep["window"]["rows"] == 4


def test_by_tool_marks_uncovered_and_cmd_family():
    rows = base_calls() + [tool_result(11, tool="terminal", chars=4000), tool_result(12, tcid="c2", tool="skill_view",
                                                                                   chars=9000, lines=300),
                           rule(10, sid="s1", cmd_family="pytest")]
    rep = report(rows)
    bt = rep["breakdowns"]["by_tool"]
    assert [b["tool"] for b in bt] == ["skill_view", "terminal"]
    assert bt[0]["covered_by"] is None and bt[1]["covered_by"] == "big_output"
    assert bt[0]["est_tokens"] == 2250
    fam = rep["breakdowns"]["big_output_by_cmd_family"]
    assert fam[0]["cmd_family"] == "pytest" and fam[0]["events"] == 1
    json.dumps(rep)  # JSON-encodable


def test_cli_reproduces_build_report(tmp_path):
    d = tmp_path / "events"
    rows = base_calls() + chat_rows() + [rule(10, sid="", orig=12000, after=3000), tool_result(11)]
    for r in rows:
        assert events.append(d, r)
    proc = subprocess.run([sys.executable, "-m", "rtu.analytics", str(d), "--days", "14", "--now", NOW],
                          cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    expected = analytics.build_report(list(events.read_events(d)), settings.defaults(), days=14, now=NOW)
    assert json.loads(proc.stdout) == json.loads(json.dumps(expected))
    assert get_rule(expected, "big_output")["events"] == 1


def test_daily_series_is_zero_filled_utc_days_oldest_first():
    # NOW = 2026-12-13T00:00Z, 14 days -> window 2026-11-29T00:00Z .. 2026-12-13T00:00Z = 15 UTC dates
    rep = report(base_calls())
    daily = rep["daily"]
    assert [d["date"] for d in daily][:2] == ["2026-11-29", "2026-11-30"] and daily[-1]["date"] == "2026-12-13"
    assert len(daily) == 15 and len({d["date"] for d in daily}) == 15
    busy = [d for d in daily if d["api_calls"]]
    assert [d["date"] for d in busy] == ["2026-12-10"]  # base_calls all sit at T0 = 2026-12-10
    assert all(d == {"date": d["date"], "token_eq": 0.0, "api_calls": 0, "rule_events": 0, "legacy_events": 0}
               for d in daily if d["date"] != "2026-12-10")
    # the same calls and weights as totals
    assert approx(sum(d["token_eq"] for d in daily), rep["totals"]["token_eq"])
    assert sum(d["api_calls"] for d in daily) == rep["totals"]["api_calls"]
    json.dumps(daily)


def test_daily_series_window_edges():
    t0_days = 3  # T0 is 3 days before NOW
    first = call("a", -(14 - t0_days) * 86400, 100, 0, 0)        # exactly at the window start: included
    before = call("b", -(14 - t0_days) * 86400 - 1, 700, 0, 0)    # one second earlier: outside
    last = call("c", t0_days * 86400, 300, 0, 0)                  # exactly at NOW: included, on the last day
    late = rule(t0_days * 86400 - 1, sid="c")                      # 2026-12-12T23:59:59Z
    daily = report([first, before, last, late])["daily"]
    assert daily[0] == {"date": "2026-11-29", "token_eq": 100.0, "api_calls": 1, "rule_events": 0, "legacy_events": 0}
    assert daily[-1]["date"] == "2026-12-13" and daily[-1]["token_eq"] == 300.0
    assert daily[-2]["date"] == "2026-12-12" and daily[-2]["rule_events"] == 1
    assert sum(d["api_calls"] for d in daily) == 2
    assert len(report([first], days=1)["daily"]) == 2  # 12-12 00:00 .. 12-13 00:00 touches two dates


def test_daily_series_counts_legacy_events_apart():
    leg = dict(rule(10, sid="s1", tcid="L1"), source="cost-guard-v1")
    leg_old = dict(rule(-20 * 86400, sid="s1", tcid="L2"), source="cost-guard-v1")  # outside the window
    live = rule(20, sid="s1", tcid="c9")
    day = next(d for d in report(base_calls() + [leg, leg_old, live])["daily"] if d["date"] == "2026-12-10")
    assert day["legacy_events"] == 1 and day["rule_events"] == 1


def _naive_saving(row, rows, rates):
    """Reference: the original O(n) per-event scan (sorted calls of the session, stop at compaction)."""
    sid = row["session_id"]
    tsr = row["ts"]
    calls = sorted((r for r in rows if r["type"] == "api_call" and r["session_id"] == sid),
                   key=lambda r: (r["ts"], r["api_call_count"]))
    stops = [r["ts"] for r in rows if r["type"] == "compaction" and sid in (r["session_id"], r["old_session_id"])
             and r["ts"] > tsr]
    stop = min(stops, default=None)
    later = [c for c in calls if c["ts"] > tsr and (stop is None or c["ts"] < stop)]
    if not later:
        return 0.0
    f_r, f_w, tau = rates["cache_read"], rates["cache_write"], rates["tokens_per_char"]
    d_t = tau * (row["orig_chars"] - row["after_chars"])
    phi = f_w if later[0]["cache_write"] > 0 else 1.0
    return d_t * (phi + sum(analytics.call_pew(c, f_r, f_w)[2] for c in later[1:]))


def test_fast_event_saving_matches_the_naive_scan():
    import random
    rnd = random.Random(7)
    rows = []
    for i in range(600):
        sid = f"s{i % 3}"
        rows.append(call(sid, i * 10, rnd.randint(0, 3000), rnd.randint(0, 90000), rnd.choice([0, 0, 2000]),
                         n=i // 3, msgs=i // 3))
        if i % 7 == 0:
            rows.append(rule(i * 10 + rnd.choice([0, 3, 5]), sid=sid, tcid=f"t{i}", orig=rnd.randint(9000, 40000),
                             after=3000))
        if i % 150 == 75:
            rows.append({"v": 2, "ts": ts(i * 10 + 4), "type": "compaction", "session_id": f"n{i}",
                         "tool_call_id": "", "old_session_id": sid, "before_tokens": 1, "after_tokens": 1})
    rates = settings.defaults()["rates"]
    windowed = sorted(rows, key=analytics._sort_key)
    cx = analytics._Ctx(windowed, rates)
    for r in rows:
        if r["type"] == "rule_event":
            assert approx(analytics.event_saving(r, cx)["gross"], _naive_saving(r, rows, rates), 1e-6), r["ts"]


def test_report_is_fast_with_one_huge_session():
    import time
    rows = [call("one", i, 1500, 60000 + i % 5000, 2000 if i % 10 == 0 else 0, n=i, msgs=i // 2)
            for i in range(24000)]
    rows += [rule(i * 24 + 1, sid="one", tcid=f"t{i}", orig=30000, after=3000) for i in range(500)]
    rows += [rule(i * 24 + 2, rule_name="big_read", sid="one", tcid=f"r{i}", orig=300000, after=8000)
             for i in range(500)]
    t = time.perf_counter()
    rep = analytics.build_report(rows, settings.defaults(), days=14, now="2026-12-11T00:00:00.000Z")
    took = time.perf_counter() - t
    assert get_rule(rep, "big_output")["events"] == 500 and get_rule(rep, "big_read")["events"] == 500
    assert took < 3.0, took
